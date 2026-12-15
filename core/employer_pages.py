"""Read bounded public HTTPS pages on a candidate employer origin."""
import http.client
import ipaddress
import socket
import ssl
from urllib.parse import urldefrag, urljoin, urlsplit
from urllib.robotparser import RobotFileParser

from bs4 import BeautifulSoup

from .career_pages import CRAWLER_NAME


class EmployerPageGone(ValueError):
    """The employer returned a definitive missing-page status."""


class EmployerRedirect(ValueError):
    def __init__(self, destination):
        self.destination = destination
        super().__init__(f"Redirect outside employer origin: {urlsplit(destination).hostname}")


def read_public(url):
    u = urlsplit(url)
    if not u.hostname or u.scheme != "https" or u.port not in (443, None) or u.username or u.password:
        raise ValueError("Expected public HTTPS page")
    addresses = socket.getaddrinfo(u.hostname, 443, type=socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(row[4][0]).is_global for row in addresses):
        raise ValueError("Non-public origin")
    # Connect to the checked address and validate TLS for the original hostname.
    with socket.create_connection((addresses[0][4][0], 443), timeout=8) as raw:
        with ssl.create_default_context().wrap_socket(raw, server_hostname=u.hostname) as secure:
            conn = http.client.HTTPSConnection(u.hostname, timeout=8)
            conn.sock = secure
            try:
                conn.request("GET", (u.path or "/") + ("?" + u.query if u.query else ""),
                             headers={"User-Agent": CRAWLER_NAME, "Accept": "text/html,text/plain"})
                r = conn.getresponse()
                if r.status != 200:
                    return r.status, "", r.getheader("Location")
                body = r.read(4_000_001)
                if len(body) > 4_000_000:
                    raise ValueError("Page exceeds size limit")
                return r.status, body.decode(r.headers.get_content_charset() or "utf-8", errors="replace"), None
            finally:
                conn.close()


def employer_url(home, url):
    root = urlsplit(home).hostname.removeprefix("www.")
    u = urlsplit(url)
    return (u.scheme == "https" and u.port in (443, None) and u.username is None and u.password is None
            and u.hostname in {root, "www." + root, "in." + root, "careers." + root, "jobs." + root, "career." + root})


def employer_reader(home):
    policies = {}

    def follow(url, *, robots=False):
        seen = set()
        for _ in range(6):
            url = urldefrag(url).url
            if not employer_url(home, url):
                raise ValueError(f"Outside employer origin: {urlsplit(url).netloc}")
            if url in seen:
                raise ValueError("Redirect loop")
            seen.add(url)
            if not robots:
                policy_url = urljoin(url, "/robots.txt")
                if policy_url not in policies:
                    _, status, body = follow(policy_url, robots=True)
                    if status not in (200, 404, 410):
                        raise ValueError(f"Robots rules returned HTTP {status}")
                    parser = RobotFileParser()
                    parser.parse(body.splitlines())
                    policies[policy_url] = parser
                if not policies[policy_url].can_fetch(CRAWLER_NAME, url):
                    raise ValueError("Page disallowed by robots.txt")
            status, body, location = read_public(url)
            if status not in (301, 302, 303, 307, 308):
                return url, status, body
            if not location:
                raise ValueError("Redirect without destination")
            url = urljoin(url, location)
            if not robots and not employer_url(home, url):
                raise EmployerRedirect(url)
        raise ValueError("Too many redirects")

    def read(url):
        final, status, body = follow(url)
        if status in (404, 410):
            raise EmployerPageGone(f"Employer page returned {status}")
        if status != 200:
            raise ValueError(f"Employer page returned {status}")
        soup = BeautifulSoup(body, "html.parser")
        soup.employer_url = final
        return soup
    return read
