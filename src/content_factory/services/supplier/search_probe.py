"""Fixed read-only probe of a TikTok search page.

The probe is one fixed JavaScript snapshot executed through the browser
session. It reads the final URL, the title, the visible anchors and the number
of visible search-card containers. It never clicks, types, navigates or
changes the page. All decisions - which link is a card and whether it is a
video or a photo - are made in Python.

TikTok's product contract is the URL shape ``/@author/video/<id>`` and
``/@author/photo/<id>``. CSS classes, ``AVideoContainer``, ``video-count`` and
``data-e2e`` are layout details: the probe records the card containers as a
page fact, but cards are selected by URL only.
"""

from __future__ import annotations

import re
from dataclasses import replace
from urllib.parse import urlsplit, urlunsplit

from loguru import logger

from content_factory.exceptions.errors import SupplierError
from content_factory.schemas.supplier.probe_candidate import LinkType, ProbeCandidate
from content_factory.schemas.supplier.search import SearchCard
from content_factory.schemas.supplier.search_probe import SearchProbe
from content_factory.services.supplier.mcp_session import McpSession

_MAX_CANDIDATES = 500
_TRUNCATION_MARKERS = ("...", "…")

_CONTENT_LINK_RE = re.compile(
    r"https?://(?:www\.)?tiktok\.com/@([^/?#]+)/(video|photo)(?:/|$)",
    re.IGNORECASE,
)
_CONTENT_CARD_RE = re.compile(
    r"https?://(?:www\.)?tiktok\.com/@([^/?#]+)/(video|photo)/(\d+)",
    re.IGNORECASE,
)
_HREF_RE = re.compile(r'href="([^"]*)"')
# MCP отдаёт ref либо коротким ``rN``, либо 32-символьным hex-id элемента.
_REF_RE = re.compile(r"\[(r\d+|[0-9a-f]{32})\]", re.IGNORECASE)

_SEARCH_PROBE_TEMPLATE = """
(() => {
  const limit = __LIMIT__;
  const isVisible = (element) => {
    const style = window.getComputedStyle(element);
    const rect = element.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0 &&
      style.visibility !== 'hidden' && style.display !== 'none' &&
      style.opacity !== '0';
  };
  const anchors = Array.from(document.querySelectorAll('a[href]'));
  const candidates = [];
  for (const anchor of anchors) {
    if (candidates.length >= limit) {
      break;
    }
    const href = anchor.href || '';
    if (!href) {
      continue;
    }
    candidates.push({
      href: href,
      ref: null,
      tag: anchor.tagName.toLowerCase(),
      visible: isVisible(anchor),
    });
  }
  const markers = Array.from(
    document.querySelectorAll('[data-e2e="search_top-item"]')
  ).filter(
    (element) => isVisible(element) && element.querySelector('a[href]') !== null
  ).length;
  return {
    url: location.href,
    title: document.title,
    candidates: candidates,
    card_markers: markers,
    truncated: anchors.length > candidates.length,
  };
})()
"""
SEARCH_PROBE_SCRIPT = _SEARCH_PROBE_TEMPLATE.replace("__LIMIT__", str(_MAX_CANDIDATES))


class SearchProbeError(SupplierError):
    """The fixed search probe returned a payload the Python side rejects."""


def normalize_url(url: str) -> str:
    """Return an absolute TikTok URL for a probe or DOM href."""
    value = url.strip()
    if value.startswith("//"):
        return f"https:{value}"
    if value.startswith("/"):
        return f"https://www.tiktok.com{value}"
    return value


def _classify_link(href: str) -> LinkType:
    """Return the TikTok content type of a link, or ``other``.

    The type is read from the path segment, so a DOM href truncated to
    ``/video/...`` still binds its ref to the full probe card.
    """
    match = _CONTENT_LINK_RE.search(normalize_url(href))
    if match is None:
        return "other"
    return "video" if match.group(2).lower() == "video" else "photo"


def parse_probe_payload(raw: object) -> SearchProbe:
    """Validate the raw probe payload and build a probe snapshot.

    Args:
        raw: Value returned by the fixed read-only script.

    Returns:
        The validated page snapshot.

    Raises:
        SearchProbeError: The payload is not an object, lacks a required
            field, has a field of the wrong type, exceeds the candidate
            limit or carries a truncated ``href``.
    """
    if not isinstance(raw, dict):
        raise SearchProbeError("проба страницы вернула не объект")
    url = _required_text(raw, "url")
    title = _required_text(raw, "title", allow_empty=True)
    candidates_raw = raw.get("candidates")
    if not isinstance(candidates_raw, list):
        raise SearchProbeError("проба страницы вернула не список кандидатов")
    if len(candidates_raw) > _MAX_CANDIDATES:
        raise SearchProbeError(
            f"проба страницы вернула {len(candidates_raw)} кандидатов при лимите {_MAX_CANDIDATES}"
        )
    truncated = raw.get("truncated")
    if not isinstance(truncated, bool):
        raise SearchProbeError("проба страницы не сообщила признак усечения")
    card_markers = raw.get("card_markers", 0)
    if isinstance(card_markers, bool) or not isinstance(card_markers, int) or card_markers < 0:
        raise SearchProbeError("проба страницы вернула неверное число карточек")
    candidates = tuple(_parse_candidate(item) for item in candidates_raw)
    return SearchProbe(
        url=url,
        title=title,
        candidates=candidates,
        card_markers=card_markers,
        truncated=truncated,
    )


def _required_text(raw: dict[object, object], key: str, *, allow_empty: bool = False) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or (not value and not allow_empty):
        raise SearchProbeError(f"проба страницы не вернула поле {key}")
    return value


def _parse_candidate(item: object) -> ProbeCandidate:
    if not isinstance(item, dict):
        raise SearchProbeError("проба страницы вернула неверного кандидата")
    href = item.get("href")
    if not isinstance(href, str) or not href:
        raise SearchProbeError("кандидат пробы не содержит href")
    if any(marker in href for marker in _TRUNCATION_MARKERS):
        raise SearchProbeError(f"кандидат пробы содержит обрезанный href: {href}")
    if "ref" not in item:
        raise SearchProbeError("кандидат пробы не содержит ref")
    ref = item.get("ref")
    if ref is not None and (not isinstance(ref, str) or not ref):
        raise SearchProbeError("кандидат пробы содержит неверный ref")
    tag = item.get("tag")
    if not isinstance(tag, str) or not tag:
        raise SearchProbeError("кандидат пробы не содержит tag")
    visible = item.get("visible")
    if not isinstance(visible, bool):
        raise SearchProbeError("кандидат пробы не содержит visible")
    return ProbeCandidate(
        href=normalize_url(href),
        ref=ref,
        tag=tag.lower(),
        visible=visible,
        link_type=_classify_link(href),
    )


def extract_search_cards(probe: SearchProbe) -> list[SearchCard]:
    """Select TikTok video and photo cards from one probe snapshot.

    Cards are selected by the URL contract, not by a CSS class. Links to a
    profile, music or a hashtag are ignored. Duplicates are removed by author,
    content type and id with the first occurrence kept.

    Args:
        probe: Validated page snapshot.

    Returns:
        Cards in page order with a full ``href`` and the MCP ``ref`` when the
        probe could attach one.
    """
    cards: list[SearchCard] = []
    seen: set[tuple[str, str, str]] = set()
    for candidate in probe.candidates:
        if not candidate.visible or candidate.link_type == "other":
            continue
        key = _content_key(candidate.href)
        if key is None or key in seen:
            continue
        seen.add(key)
        cards.append(
            SearchCard(
                href_prefix=_canonical_content_url(candidate.href),
                ref=candidate.ref or "",
                is_video=candidate.link_type == "video",
            )
        )
    return cards


def visible_content_count(probe: SearchProbe) -> int:
    """Count visible links that follow the full TikTok content URL contract.

    This is the page-side signal of drift: it is compared with the cards the
    collector actually extracted. It is deliberately independent of CSS
    classes and ``data-e2e`` markers. A content-shaped link without an id is
    not a card the collector could store, so it cannot turn an empty page
    into drift.
    """
    return sum(
        1
        for candidate in probe.candidates
        if candidate.visible and _content_key(candidate.href) is not None
    )


def parse_dom_cards(dom: str) -> list[SearchCard]:
    """Parse content cards from the simplified DOM of TikTok search.

    Older markup marks a card with ``AVideoContainer`` and closes it with
    ``video-count``; current markup has neither. Both are read the same way:
    an anchor line is a card only when its href follows the TikTok content
    path. A truncated href such as ``/video/...`` keeps its type and ref: the
    caller takes the full URL from the probe candidate.

    Args:
        dom: Simplified DOM returned by the MCP ``dom`` action.

    Returns:
        Cards in DOM order.
    """
    cards: list[SearchCard] = []
    for line in dom.splitlines():
        if "href=" not in line:
            continue
        href_match = _HREF_RE.search(line)
        ref_match = _REF_RE.search(line)
        if href_match is None or ref_match is None:
            continue
        href = href_match.group(1)
        link_type = _classify_link(href)
        if link_type == "other":
            continue
        cards.append(
            SearchCard(
                href_prefix=href,
                ref=ref_match.group(1),
                is_video=link_type == "video",
            )
        )
    return cards


def _attach_dom_refs(probe: SearchProbe, dom: str) -> SearchProbe:
    """Attach MCP refs from the simplified DOM to probe candidates.

    The DOM truncates long hrefs, sometimes in the middle of the author name,
    so an exact match is not always possible. The probe and the DOM return
    anchors in page order: an unmatched candidate takes the next unused DOM
    ref of the same content type.

    Args:
        probe: Validated page snapshot with refs possibly missing.
        dom: Simplified DOM of the same page.

    Returns:
        The snapshot with refs filled where the DOM could provide one.
    """
    dom_cards = parse_dom_cards(dom)
    if not dom_cards:
        return probe
    indexes = [
        index
        for index, candidate in enumerate(probe.candidates)
        if candidate.visible and candidate.link_type != "other"
    ]
    if not indexes:
        return probe
    candidates = list(probe.candidates)
    used: set[int] = set()
    for index in indexes:
        card = candidates[index]
        match = _matching_dom_card(card, dom_cards, used)
        if match is not None:
            used.add(match)
            candidates[index] = replace(card, ref=dom_cards[match].ref)
    for index in indexes:
        if candidates[index].ref:
            continue
        match = _next_dom_card(candidates[index], dom_cards, used)
        if match is None:
            continue
        used.add(match)
        candidates[index] = replace(candidates[index], ref=dom_cards[match].ref)
    return replace(probe, candidates=tuple(candidates))


def _matching_dom_card(
    candidate: ProbeCandidate,
    dom_cards: list[SearchCard],
    used: set[int],
) -> int | None:
    for index, card in enumerate(dom_cards):
        if index in used or card.is_video != (candidate.link_type == "video"):
            continue
        if _href_matches(candidate.href, card.href_prefix):
            return index
    return None


def _next_dom_card(
    candidate: ProbeCandidate,
    dom_cards: list[SearchCard],
    used: set[int],
) -> int | None:
    for index, card in enumerate(dom_cards):
        if index not in used and card.is_video == (candidate.link_type == "video"):
            return index
    return None


def _href_matches(full_href: str, dom_href: str) -> bool:
    full = normalize_url(full_href).split("?", 1)[0]
    prefix = normalize_url(dom_href).split("?", 1)[0]
    for marker in _TRUNCATION_MARKERS:
        if prefix.endswith(marker):
            prefix = prefix[: -len(marker)]
    if not prefix:
        return False
    return full == prefix or full.startswith(prefix)


def probe_search_page(session: McpSession) -> SearchProbe:
    """Read one fixed snapshot of the current search page.

    The fixed script is read-only. The simplified DOM is read only to attach
    MCP refs to the probe candidates; the probe remains the single source of
    which cards the page shows.

    Args:
        session: Open page session with the fixed JS and DOM actions.

    Returns:
        Validated snapshot with full hrefs.

    Raises:
        SearchProbeError: The script payload is malformed.
        SupplierError: The script or the DOM call failed.
    """
    raw = session.execute_js(SEARCH_PROBE_SCRIPT)
    probe = parse_probe_payload(raw)
    if probe.truncated:
        logger.bind(
            candidates=len(probe.candidates),
            limit=_MAX_CANDIDATES,
        ).warning(
            "Проба страницы ограничила список {} кандидатами",
            _MAX_CANDIDATES,
        )
    if not _needs_refs(probe):
        return probe
    dom = session.get_dom()
    return _attach_dom_refs(probe, dom)


def _needs_refs(probe: SearchProbe) -> bool:
    return any(
        candidate.visible and candidate.link_type != "other" and candidate.ref is None
        for candidate in probe.candidates
    )


def _content_key(href: str) -> tuple[str, str, str] | None:
    match = _CONTENT_CARD_RE.search(normalize_url(href))
    if match is None:
        return None
    return match.group(1).lower(), match.group(2).lower(), match.group(3)


def _canonical_content_url(href: str) -> str:
    parts = urlsplit(normalize_url(href))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
