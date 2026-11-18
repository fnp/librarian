# This file is part of Librarian, licensed under GNU Affero GPLv3 or later.
# Copyright © Fundacja Wolne Lektury. See NOTICE for more information.
#
"""HTTP service building ebooks from WL documents.

    POST /build/<format>    multipart body: `doc` files, `options` (JSON)
    GET  /version           builder version
    GET  /health

Each `doc` is a WLXML document named `<slug>.xml`: the main document
and all its descendants. The main document's slug is given in the
`main` option. Images and covers are not included: they are downloaded
from the absolute URLs in the documents, and only from
LIBRARIAN_SERVER_ALLOWED_HOSTS (see librarian.fetcher).

Configuration (environment variables):
    LIBRARIAN_SERVER_TOKENS         whitespace-separated access tokens
    LIBRARIAN_SERVER_ALLOWED_HOSTS  whitespace-separated hosts to fetch from
    LIBRARIAN_SERVER_IMAGE_TAG      appended to the reported version
    LIBRARIAN_SERVER_MAX_SIZE       max request size in bytes

Builds change the working directory (see pdf.transform), so the server
must run with one thread per process, e.g. gunicorn's sync workers.
"""
import hmac
import json
import io
import logging
import os
import re
import shutil
import subprocess
import tempfile
from flask import Flask, Response, abort, jsonify, request
from lxml import etree
from librarian import DirDocProvider, UnicodeException
from librarian.fetcher import Fetcher


logger = logging.getLogger(__name__)

SLUG_RE = re.compile(r'^[a-z0-9-]+$')
MAX_DOCS = 1000
META_KEYS = {'cover_url', 'cover_by', 'cover_source'}


class BadRequest(Exception):
    """The request itself is invalid (400)."""


class BuildError(Exception):
    """The request is valid, but the document can't be built (422)."""
    def __init__(self, message, log=None):
        super().__init__(message)
        self.log = log


def get_version():
    from importlib.metadata import version
    v = version('librarian')
    tag = os.environ.get('LIBRARIAN_SERVER_IMAGE_TAG')
    if tag:
        v += '+' + tag
    return v


# Documents.

def save_docs(docs, target_dir):
    """Saves the uploaded documents as <slug>.xml files in target_dir."""
    if not docs:
        raise BadRequest('No documents.')
    if len(docs) > MAX_DOCS:
        raise BadRequest('Too many documents.')
    for doc in docs:
        name = doc.filename or ''
        if not (name.endswith('.xml') and SLUG_RE.match(name[:-4])):
            raise BadRequest('Invalid document name: %s' % name)
        path = os.path.join(target_dir, name)
        if os.path.exists(path):
            raise BadRequest('Duplicate document: %s' % name)
        doc.save(path)


def check_xml(xml_dir):
    """Rejects documents with DTDs, which could include local files.

    URLs are checked when downloading, by the Fetcher.
    """
    # Don't resolve any entities, local files included.
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    for name in sorted(os.listdir(xml_dir)):
        try:
            tree = etree.parse(os.path.join(xml_dir, name), parser=parser)
        except etree.XMLSyntaxError as e:
            raise BuildError('%s: %s' % (name, e))
        if tree.docinfo.internalDTD is not None:
            raise BuildError('%s: DTDs are not allowed.' % name)


# Options.

def validate_options(options, allowed):
    if not isinstance(options, dict):
        raise BadRequest('Options must be an object.')
    if 'main' not in options:
        raise BadRequest('No main option.')
    unknown = set(options) - set(allowed)
    if unknown:
        raise BadRequest('Unknown options: %s' % ', '.join(sorted(unknown)))
    for key, value in options.items():
        if not allowed[key](value):
            raise BadRequest('Invalid value for option %s.' % key)
    return options


def is_slug(value):
    return isinstance(value, str) and SLUG_RE.match(value)


def is_str(value):
    return value is None or isinstance(value, str)


def is_str_list(value):
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


def is_meta(value):
    return isinstance(value, dict) and not set(value) - META_KEYS and all(
        isinstance(v, str) for v in value.values())


def is_cover_class(value):
    from librarian.cover import COVER_CLASSES
    return value is None or value in COVER_CLASSES


COMMON_OPTIONS = {
    'main': is_slug,
    'meta': is_meta,
    'cover_logo': is_str,
    'fundraising': is_str_list,
    'cover_class': is_cover_class,
}


# Builders.

def make_cover_factory(options, logo):
    from librarian.cover import make_cover

    def make(*args, **kwargs):
        if options.get('cover_class'):
            kwargs['cover_class'] = options['cover_class']
        if logo is not None:
            kwargs['cover_logo'] = io.BytesIO(logo)
        return make_cover(*args, **kwargs)
    return make


def build_pdf(xml_dir, options, logo, fetcher):
    from librarian.parser import WLDocument
    doc = WLDocument.from_file(
        os.path.join(xml_dir, options['main'] + '.xml'),
        provider=DirDocProvider(xml_dir),
        meta_fallbacks=options.get('meta') or None,
    )
    return doc.as_pdf(
        cover=make_cover_factory(options, logo),
        customizations=options.get('customizations'),
        fundraising=options.get('fundraising'),
        fetcher=fetcher,
    )


def builder2(builder_class):
    def build(xml_dir, options, logo, fetcher):
        from librarian.document import WLDocument
        doc = WLDocument(
            filename=os.path.join(xml_dir, options['main'] + '.xml'),
            provider=DirDocProvider(xml_dir),
        )
        doc.meta.update(options.get('meta') or {})
        return builder_class(
            fundraising=options.get('fundraising'),
            cover=make_cover_factory(options, logo),
            fetcher=fetcher,
        ).build(doc)
    return build


def get_formats():
    from librarian.builders import EpubBuilder, MobiBuilder
    return {
        # format: (builder, allowed options, content type)
        'pdf': (build_pdf, dict(
            COMMON_OPTIONS,
            customizations=is_str_list,
        ), 'application/pdf'),
        'epub': (builder2(EpubBuilder), COMMON_OPTIONS, 'application/epub+zip'),
        'mobi': (builder2(MobiBuilder), COMMON_OPTIONS, 'application/x-mobipocket-ebook'),
    }


def build(fmt, docs, options, fetcher):
    formats = get_formats()
    if fmt not in formats:
        abort(404)
    builder, allowed_options, content_type = formats[fmt]
    options = validate_options(options, allowed_options)

    xml_dir = tempfile.mkdtemp(prefix='librarian-server-')
    try:
        save_docs(docs, xml_dir)
        if not os.path.exists(os.path.join(xml_dir, options['main'] + '.xml')):
            raise BadRequest('Main document %s.xml not sent.' % options['main'])
        check_xml(xml_dir)

        try:
            logo = None
            if options.get('cover_logo'):
                logo = fetcher.fetch(options['cover_logo'])
            output = builder(xml_dir, options, logo, fetcher)
        except FileNotFoundError as e:
            # DirDocProvider couldn't find a descendant.
            raise BuildError('Document not sent: %s' % os.path.basename(
                e.filename or ''))
        except UnicodeException as e:
            raise BuildError(str(e), getattr(e, 'log', None))
        except subprocess.CalledProcessError as e:
            # ebook-convert for MOBI.
            raise BuildError(str(e))
        return output.get_bytes(), content_type
    finally:
        shutil.rmtree(xml_dir, ignore_errors=True)


# The app.

def create_app():
    app = Flask(__name__)
    tokens = os.environ.get('LIBRARIAN_SERVER_TOKENS', '').split()
    allowed_hosts = set(os.environ.get('LIBRARIAN_SERVER_ALLOWED_HOSTS', '').split())
    app.config['MAX_CONTENT_LENGTH'] = int(
        os.environ.get('LIBRARIAN_SERVER_MAX_SIZE', 50 * 1024 * 1024))
    version = get_version()
    fetcher = Fetcher(allowed_hosts=allowed_hosts, timeout=30)

    def authorized():
        auth = request.headers.get('Authorization', '')
        if not auth.startswith('Bearer '):
            return False
        given = auth[len('Bearer '):].encode('utf-8')
        # Compare against all tokens, so timing doesn't tell which one matched.
        return any([hmac.compare_digest(given, t.encode('utf-8')) for t in tokens])

    @app.get('/health')
    def health():
        return jsonify(status='ok')

    @app.get('/version')
    def get_version_view():
        return jsonify(version=version)

    @app.post('/build/<fmt>')
    def build_view(fmt):
        if not authorized():
            return jsonify(error='Unauthorized.'), 401
        try:
            options = json.loads(request.form.get('options') or '{}')
        except ValueError:
            return jsonify(error='Invalid options JSON.'), 400

        try:
            content, content_type = build(
                fmt, request.files.getlist('doc'), options, fetcher)
        except BadRequest as e:
            return jsonify(error=str(e)), 400
        except BuildError as e:
            logger.info('Build failed: %s', e)
            return jsonify(error=str(e), log=e.log), 422

        response = Response(content, content_type=content_type)
        response.headers['X-Builder-Version'] = version
        return response

    return app
