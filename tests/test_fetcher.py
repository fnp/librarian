# This file is part of Librarian, licensed under GNU Affero GPLv3 or later.
# Copyright © Fundacja Wolne Lektury. See NOTICE for more information.
#
from http.server import HTTPServer, BaseHTTPRequestHandler
import io
import os
import tempfile
import threading
import unittest
from PIL import Image
from librarian.cover import make_cover
from librarian.dcparser import BookInfo
from librarian.fetcher import Fetcher, FetchError, DisallowedURL


def png():
    buf = io.BytesIO()
    Image.new('RGB', (40, 20), 'red').save(buf, format='PNG')
    return buf.getvalue()


class Handler(BaseHTTPRequestHandler):
    hits = {}

    def do_GET(self):
        Handler.hits[self.path] = Handler.hits.get(self.path, 0) + 1
        if self.path == '/a.png':
            self.send_response(200)
            self.end_headers()
            self.wfile.write(png())
        elif self.path == '/redirect-in':
            self.send_response(302)
            self.send_header('Location', '/a.png')
            self.end_headers()
        elif self.path == '/redirect-out':
            self.send_response(302)
            self.send_header('Location', 'http://evil.invalid/a.png')
            self.end_headers()
        elif self.path == '/error':
            self.send_response(500)
            self.end_headers()
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *args):
        pass


class FetcherTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = HTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.url = 'http://127.0.0.1:%d/' % cls.httpd.server_port

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()

    def setUp(self):
        Handler.hits = {}
        self.fetcher = Fetcher(allowed_hosts=['127.0.0.1', 'Example.com'], delay=0)

    def test_check(self):
        check = self.fetcher.check
        check('http://127.0.0.1/a.png')
        check('https://example.com/a.png')
        check('https://EXAMPLE.com:8443/a.png')
        for url in (
                'a.png',
                '/a.png',
                'file:///etc/passwd',
                'ftp://example.com/a.png',
                'https://evil.com/a.png',
                'https://example.com.evil.com/a.png',
                'https://example.com@evil.com/a.png',
                'https://sub.example.com/a.png',
                '//example.com/a.png',
                ):
            with self.subTest(url=url):
                with self.assertRaises(DisallowedURL):
                    check(url)

    def test_no_restrictions(self):
        with tempfile.NamedTemporaryFile(delete=False) as f:
            f.write(b'local')
        try:
            self.assertEqual(Fetcher().fetch('file://' + f.name), b'local')
        finally:
            os.unlink(f.name)

    def test_fetch(self):
        self.assertEqual(self.fetcher.fetch(self.url + 'a.png'), png())

    def test_redirects(self):
        self.assertEqual(self.fetcher.fetch(self.url + 'redirect-in'), png())
        with self.assertRaises(DisallowedURL):
            self.fetcher.fetch(self.url + 'redirect-out')
        # Not retried.
        self.assertEqual(Handler.hits['/redirect-out'], 1)

    def test_errors(self):
        with self.assertRaises(FetchError):
            self.fetcher.fetch(self.url + 'missing')
        self.assertEqual(Handler.hits['/missing'], 1)
        with self.assertRaises(FetchError):
            self.fetcher.fetch(self.url + 'error')
        self.assertEqual(Handler.hits['/error'], 3)

    def test_max_size(self):
        with self.assertRaises(FetchError):
            Fetcher(allowed_hosts=['127.0.0.1'], max_size=10).fetch(self.url + 'a.png')

    def test_cover(self):
        def info(url):
            return BookInfo.from_bytes((
                '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" '
                'xmlns:dc="http://purl.org/dc/elements/1.1/">'
                '<rdf:Description rdf:about="http://example.com/">'
                '<dc:title>T</dc:title><dc:creator>A, B</dc:creator>'
                '<dc:relation.coverImage.url>%s</dc:relation.coverImage.url>'
                '</rdf:Description></rdf:RDF>' % url).encode('utf-8'),
                validate_required=False)

        make_cover(info(self.url + 'a.png'), width=200, fetcher=self.fetcher).output_file()
        self.assertEqual(Handler.hits['/a.png'], 1)
        with self.assertRaises(DisallowedURL):
            make_cover(info('https://evil.com/a.png'), width=200, fetcher=self.fetcher).output_file()
