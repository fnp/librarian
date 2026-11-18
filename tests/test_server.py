# This file is part of Librarian, licensed under GNU Affero GPLv3 or later.
# Copyright © Fundacja Wolne Lektury. See NOTICE for more information.
#
from functools import partial
from http.server import HTTPServer, SimpleHTTPRequestHandler
import io
import json
import os
import re
import shutil
import tempfile
import threading
import unittest
from unittest import mock
import zipfile
from PIL import Image
from .utils import get_fixture

try:
    from librarian.server import create_app
except ImportError:
    create_app = None


TOKEN = 'test-token'
DOCS = {
    'poezye': 'asnyk_zbior.xml',
    'miedzy-nami-nic-nie-bylo': 'miedzy-nami-nic-nie-bylo.xml',
    'do-mlodych': 'do-mlodych.xml',
}


def read_fixture(name):
    with open(get_fixture('text', name), 'rb') as f:
        content = f.read()
    # Covers would be downloaded from the network.
    return re.sub(rb'<dc:relation\.coverImage\.url[^>]*>[^<]*</dc:relation\.coverImage\.url>', b'', content)


def default_docs():
    return {slug: read_fixture(name) for slug, name in DOCS.items()}


class ServerTestBase(unittest.TestCase):
    allowed_hosts = 'example.com'

    def setUp(self):
        env = {
            'LIBRARIAN_SERVER_TOKENS': 'other-token ' + TOKEN,
            'LIBRARIAN_SERVER_ALLOWED_HOSTS': self.allowed_hosts,
        }
        with mock.patch.dict(os.environ, env):
            self.client = create_app().test_client()

    def post(self, fmt='epub', docs=None, options=None, main='poezye', token=TOKEN):
        """Posts docs ({slug: content} or [(filename, content)]) for building."""
        if docs is None:
            docs = default_docs()
        if isinstance(docs, dict):
            docs = [('%s.xml' % slug, content) for slug, content in docs.items()]
        options = dict({'main': main} if main else {}, **(options or {}))
        data = {
            'doc': [(io.BytesIO(content), name) for name, content in docs],
            'options': json.dumps(options),
        }
        headers = {'Authorization': 'Bearer ' + token} if token else {}
        return self.client.post('/build/' + fmt, data=data, headers=headers)

    def assert_error(self, response, status, text):
        self.assertEqual(response.status_code, status, response.data)
        self.assertIn(text, response.get_json()['error'])

    def with_ilustr(self, src):
        main = read_fixture('miedzy-nami-nic-nie-bylo.xml').replace(
            b'</liryka_lp>',
            ('<ilustr src="%s" alt="Obrazek"/></liryka_lp>' % src).encode('utf-8'))
        return {'miedzy-nami-nic-nie-bylo': main}

    def with_cover_logo_url(self, url):
        main = read_fixture('miedzy-nami-nic-nie-bylo.xml').replace(
            b'</rdf:Description>',
            ('<coverLogoUrl xmlns="">%s</coverLogoUrl></rdf:Description>' % url).encode('utf-8'))
        return {'miedzy-nami-nic-nie-bylo': main}


@unittest.skipIf(create_app is None, 'server extra not installed')
class ServerTests(ServerTestBase):
    def test_public_endpoints(self):
        self.assertEqual(self.client.get('/health').status_code, 200)
        response = self.client.get('/version')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()['version'])

    def test_unauthorized(self):
        self.assertEqual(self.post(token=None).status_code, 401)
        self.assertEqual(self.post(token='wrong').status_code, 401)

    def test_unknown_format(self):
        self.assertEqual(self.post('docx').status_code, 404)

    def test_build_epub(self):
        response = self.post('epub')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.content_type, 'application/epub+zip')
        self.assertTrue(response.headers['X-Builder-Version'])
        with zipfile.ZipFile(io.BytesIO(response.data)) as z:
            content = b''.join(
                z.read(n) for n in z.namelist() if n.endswith('html'))
        # Text from both children is included.
        self.assertIn('Między nami nic nie było'.encode('utf-8'), content)
        self.assertIn('Do młodych'.encode('utf-8'), content)

    def test_missing_child(self):
        response = self.post('epub', {'poezye': read_fixture('asnyk_zbior.xml')})
        self.assert_error(response, 422, 'miedzy-nami-nic-nie-bylo')

    def test_bad_docs(self):
        self.assert_error(self.post(docs={}), 400, 'No documents')
        poezye = read_fixture('asnyk_zbior.xml')
        for name in ('../evil.xml', 'poezye.txt', 'Poezye.xml', ''):
            with self.subTest(name=name):
                self.assert_error(
                    self.post(docs=[('poezye.xml', poezye), (name, b'')]),
                    400, 'Invalid document name')
        self.assert_error(
            self.post(docs=[('poezye.xml', poezye), ('poezye.xml', poezye)]),
            400, 'Duplicate')
        self.assert_error(self.post(main='nope'), 400, 'not sent')

    def test_bad_options(self):
        self.assert_error(self.post(main=None), 400, 'No main')
        self.assert_error(self.post(main='../x'), 400, 'main')
        self.assert_error(self.post(options={'nope': 1}), 400, 'Unknown options')
        self.assert_error(self.post(options={'cover_class': 'nope'}), 400, 'cover_class')
        self.assert_error(self.post(options={'meta': {'title': 'x'}}), 400, 'meta')
        self.assert_error(self.post(options={'cover_logo': 1}), 400, 'cover_logo')
        self.assert_error(
            self.post('pdf', options={'customizations': 'notoc'}), 400, 'customizations')
        # PDF options aren't accepted for EPUB.
        self.assert_error(
            self.post('epub', options={'customizations': []}), 400, 'Unknown options')

    def test_url_policy(self):
        main = 'miedzy-nami-nic-nie-bylo'
        self.assert_error(
            self.post(docs=self.with_ilustr('obrazek.png'), main=main), 422, 'not allowed')
        self.assert_error(
            self.post(docs=self.with_ilustr('file:///etc/passwd'), main=main), 422, 'not allowed')
        self.assert_error(
            self.post(docs=self.with_ilustr('https://evil.com/a.png'), main=main), 422, 'not allowed')
        self.assert_error(
            self.post(options={'meta': {'cover_url': 'https://evil.com/c.jpg'}}),
            422, 'not allowed')
        self.assert_error(
            self.post(options={'cover_logo': 'https://evil.com/c.jpg'}),
            422, 'not allowed')
        self.assert_error(
            self.post(
                docs=self.with_cover_logo_url('https://evil.com/c.jpg'), main=main,
                options={'cover_class': 'legacy'}),
            422, 'not allowed')

    def test_no_dtd(self):
        main = (
            b'<?xml version="1.0"?>\n'
            b'<!DOCTYPE utwor [<!ENTITY x SYSTEM "file:///etc/passwd">]>\n'
        ) + read_fixture('miedzy-nami-nic-nie-bylo.xml').split(b'?>', 1)[1].replace(
            b'</liryka_lp>', b'<strofa>&x;</strofa></liryka_lp>')
        response = self.post(
            docs={'miedzy-nami-nic-nie-bylo': main}, main='miedzy-nami-nic-nie-bylo')
        self.assert_error(response, 422, 'DTD')


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


@unittest.skipIf(create_app is None, 'server extra not installed')
class ServerFetchTests(ServerTestBase):
    """Builds that download images from an allowed host."""
    allowed_hosts = '127.0.0.1'

    @classmethod
    def setUpClass(cls):
        cls.media = tempfile.mkdtemp()
        Image.new('RGB', (100, 50), 'red').save(os.path.join(cls.media, 'a.png'))
        cls.httpd = HTTPServer(
            ('127.0.0.1', 0), partial(QuietHandler, directory=cls.media))
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.url = 'http://127.0.0.1:%d/' % cls.httpd.server_port

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        shutil.rmtree(cls.media)

    def test_build_epub_with_image(self):
        response = self.post(
            'epub', self.with_ilustr(self.url + 'a.png'), main='miedzy-nami-nic-nie-bylo')
        self.assertEqual(response.status_code, 200, response.data)
        with zipfile.ZipFile(io.BytesIO(response.data)) as z:
            images = [n for n in z.namelist() if n.endswith(('.png', '.jpg'))]
        self.assertTrue(images)

    def test_missing_image(self):
        with mock.patch('time.sleep'):
            response = self.post(
                'epub', self.with_ilustr(self.url + 'missing.png'),
                main='miedzy-nami-nic-nie-bylo')
        self.assert_error(response, 422, '404')

    @unittest.skipUnless(shutil.which('xelatex'), 'xelatex not installed')
    def test_build_pdf_with_image(self):
        response = self.post(
            'pdf', self.with_ilustr(self.url + 'a.png'), main='miedzy-nami-nic-nie-bylo',
            options={'customizations': ['notoc']})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.content_type, 'application/pdf')
        self.assertTrue(response.data.startswith(b'%PDF'))
