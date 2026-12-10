import re
from urllib.parse import urlparse

import tldextract

extract = tldextract.TLDExtract()


def get_netloc(url: str) -> str:
    if not re.match(r"^(http|ws)s?://", url):
        return ""
    result = urlparse(url)
    return result.netloc


def get_domain_label(url: str) -> str:
    return extract.extract_str(url).domain


def get_registered_domain(url: str) -> str:
    return extract.extract_str(url).top_domain_under_public_suffix


def is_same_domain_label(url1: str, url2: str) -> bool:
    return get_domain_label(url1) == get_domain_label(url2)


def is_same_origin(url1: str, url2: str) -> bool:
    parsed1 = urlparse(url1)
    parsed2 = urlparse(url2)
    return (
        parsed1.scheme == parsed2.scheme
        and parsed1.hostname == parsed2.hostname
        and parsed1.port == parsed2.port
    )


def is_schemeless_same_site(url1: str, url2: str) -> bool:
    return get_registered_domain(url1) == get_registered_domain(url2)


def is_same_site(url1: str, url2: str) -> bool:
    parsed1 = urlparse(url1)
    parsed2 = urlparse(url2)
    return parsed1.scheme == parsed2.scheme and is_schemeless_same_site(
        url1, url2
    )
