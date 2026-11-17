# This file is part of Librarian, licensed under GNU Affero GPLv3 or later.
# Copyright © Fundacja Wolne Lektury. See NOTICE for more information.
#
"""Downloading resources referenced by documents: images, covers."""
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit
from librarian import UnicodeException


USER_AGENT = 'WL Librarian (http://github.com/fnp/librarian)'


class FetchError(UnicodeException):
    """A resource couldn't be downloaded."""


class DisallowedURL(FetchError):
    """A resource's URL isn't allowed by the fetcher's policy."""


class CheckingRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Checks redirect targets against the fetcher's policy."""

    def __init__(self, fetcher):
        self.fetcher = fetcher

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self.fetcher.check(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class Fetcher:
    """Downloads resources for documents, enforcing a policy.

    allowed_hosts: hosts to download from, over HTTP(S) only;
        None means no restrictions, local files included.
    """

    def __init__(self, allowed_hosts=None, timeout=10, tries=3, delay=2,
                 max_size=50 * 1024 * 1024):
        if allowed_hosts is None:
            self.allowed_hosts = None
        else:
            self.allowed_hosts = {host.lower() for host in allowed_hosts}
        self.timeout = timeout
        self.tries = tries
        self.delay = delay
        self.max_size = max_size
        self.opener = urllib.request.build_opener(CheckingRedirectHandler(self))

    def check(self, url):
        """Raises DisallowedURL if url can't be downloaded."""
        if self.allowed_hosts is None:
            return
        # Compare the parsed host: prefix or substring checks would let
        # through things like https://allowed.host.evil.com/
        # or https://allowed.host@evil.com/.
        try:
            parts = urlsplit(url)
            host = parts.hostname
        except ValueError:
            raise DisallowedURL('Invalid URL: %s' % url)
        if parts.scheme not in ('http', 'https') or host not in self.allowed_hosts:
            raise DisallowedURL('URL not allowed: %s' % url)

    def fetch(self, url):
        """Returns the resource's content as bytes."""
        self.check(url)
        request = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
        for attempt in range(self.tries):
            try:
                with self.opener.open(request, timeout=self.timeout) as f:
                    data = f.read(self.max_size + 1)
            except urllib.error.HTTPError as e:
                # Client errors won't go away by retrying.
                if e.code < 500 or attempt == self.tries - 1:
                    raise FetchError('Cannot fetch %s: %s' % (url, e))
            except DisallowedURL:
                raise
            except Exception as e:
                if attempt == self.tries - 1:
                    raise FetchError('Cannot fetch %s: %s' % (url, e))
            else:
                if len(data) > self.max_size:
                    raise FetchError('Resource too large: %s' % url)
                return data
            time.sleep(self.delay)
