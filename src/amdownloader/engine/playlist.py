"""VOD manifest parsing: HLS playlists and DASH MPDs.

This module is the pure half of the stream-download feature.  It owns detection
rules, manifest/playlist parsing, variant and adaptation-set selection, the
honest-refusal messages, and the segment checkpoint file.  The network fetching
of manifests lives in :mod:`amdownloader.engine.planner` (to avoid a circular
import back into it) and the parallel segment execution lives in
:mod:`amdownloader.engine.download`.

Detection (decided in the design brief)
--------------------------------------
An explicit URL suffix (``.m3u8`` / ``.mpd``) wins over the HTTP ``Content-Type``
whenever they disagree, because CDNs routinely label playlists ``text/plain``.
When the suffix says nothing, the content type decides.

Refusals
--------
Everything the engine cannot honestly write raises :class:`PermanentError` with
one short user-safe sentence (see the ``*_MESSAGE`` constants): encrypted HLS,
live playlists, multi-period DASH, DASH that needs audio/video muxing, fMP4
carried inside HLS, and DASH that cannot be written as a single MP4/TS file.

Output shape
------------
HLS (MPEG-TS) and DASH with an init segment plus fMP4 media segments concatenate
to one file (``.ts`` / ``.mp4``); DASH carrying raw MPEG-TS segments also
concatenates to ``.ts``.  Anything else is refused rather than silently written
as a broken file.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.parse
import xml.etree.ElementTree as ET
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from amdownloader.engine.errors import PermanentError
from amdownloader.fs.naming import sanitize_filename

HLS = "hls"
DASH = "dash"

#: Content types that mark an HLS playlist when the URL says nothing.
HLS_CONTENT_TYPES = frozenset({
    "application/vnd.apple.mpegurl",
    "application/x-mpegurl",
    "audio/mpegurl",
    "audio/x-mpegurl",
})
#: Content types that mark a DASH manifest.
DASH_CONTENT_TYPES = frozenset({"application/dash+xml"})
HLS_SUFFIXES = (".m3u8",)
DASH_SUFFIXES = (".mpd",)

#: Hard cap on one manifest body: a playlist is text, this is enormous, and the
#: cap stops a mislabelled or malicious URL from making us buffer the internet.
MAX_MANIFEST_BYTES = 8 * 1024 * 1024

#: The checkpoint file schema version (bump on incompatible format changes).
CHECKPOINT_VERSION = 1
#: Completed segments between checkpoint writes.  8 keeps a re-add after a hard
#: crash to at most 7 duplicate segment fetches while writing a tiny JSON file
#: at most once per segment batch (a fraction of a request each).
CHECKPOINT_EVERY = 8

# Exact refusal sentences surfaced to the user (kept short; no URLs, no tracebacks).
ENCRYPTED_MESSAGE = "This stream is encrypted (AES-128); AM Downloader cannot decrypt it."
LIVE_MESSAGE = "This is a live stream; only finished (VOD) streams are supported."
MUXING_MESSAGE = "This stream needs audio/video muxing, which requires external tools."

_STREAM_INF_RE = re.compile(r"#EXT-X-STREAM-INF\s*:\s*(.*)", re.IGNORECASE)
_KEY_RE = re.compile(r"#EXT-X-KEY\s*:\s*(.*)", re.IGNORECASE)
_BYTERANGE_RE = re.compile(r"#EXT-X-BYTERANGE\s*:\s*(\d+)(?:@(\d+))?", re.IGNORECASE)
_MAP_RE = re.compile(r"#EXT-X-MAP\s*:\s*(.*)", re.IGNORECASE)
# Matches $Number$ and the padded $Number%05d$ form of the DASH template token.
_NUMBER_TOKEN_RE = re.compile(r"\$Number(?:%0\d+d)?\$")
_ATTR_RE = re.compile(r'([A-Za-z0-9_-]+)\s*=\s*("([^"]*)"|[^,\s]+)')
_DASH_NS_RE = re.compile(r"^\{[^}]*\}")
_ISO_DURATION_RE = re.compile(
    r"^P(?:(\d+)Y)?(?:(\d+)M)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:([\d.]+)S)?)?$")


@dataclass(frozen=True, slots=True)
class StreamSegment:
    """One fetchable piece of the output file, in concatenation order.

    ``start``/``end`` are an inclusive byte range *within* ``url`` when the
    manifest addresses segments that way (``EXT-X-BYTERANGE`` or DASH
    ``SegmentBase``); ``None`` means "download the whole URL".
    """

    url: str
    start: int | None = None
    end: int | None = None

    @property
    def size(self) -> int | None:
        if self.start is None or self.end is None:
            return None
        return self.end - self.start + 1


@dataclass(frozen=True, slots=True)
class HlsVariant:
    """One rendition offered by an HLS master playlist."""

    uri: str
    bandwidth: int
    codecs: str = ""


@dataclass(frozen=True, slots=True)
class StreamPlan:
    """Everything the engine needs to fetch one VOD stream."""

    kind: str                       # "hls" | "dash"
    manifest_url: str               # what the user added (the root manifest)
    playlist_url: str               # the media playlist / MPD the segments came from
    segments: tuple[StreamSegment, ...]
    init: StreamSegment | None = None   # DASH fMP4 init segment (index 0 of parts)
    container: str = "ts"           # "ts" | "mp4"
    filename: str = "stream.ts"

    def parts(self) -> tuple[StreamSegment, ...]:
        """Output-order pieces: init segment first (DASH), then media segments."""
        if self.init is None:
            return self.segments
        return (self.init,) + self.segments

    @property
    def total_bytes(self) -> int | None:
        """Sum of segment sizes, or ``None`` when any size is unknown (the usual case)."""
        sizes = [part.size for part in self.parts()]
        if any(size is None for size in sizes):
            return None
        return sum(int(size) for size in sizes)

    @property
    def digest(self) -> str:
        """Identity of this exact segment list; a checkpoint is only valid under it."""
        lines = [self.container]
        for part in self.parts():
            if part.start is None:
                lines.append(part.url)
            else:
                lines.append(f"{part.url}#{part.start}-{part.end}")
        return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


# --------------------------------------------------------------------- detection

def _path_suffix(url: str) -> str:
    try:
        path = urllib.parse.urlsplit(url).path
    except ValueError:
        return ""
    return path.lower()


def kind_from_url(url: str) -> str | None:
    """Explicit-suffix detection; wins over any content type per the design brief."""
    path = _path_suffix(url)
    if path.endswith(HLS_SUFFIXES):
        return HLS
    if path.endswith(DASH_SUFFIXES):
        return DASH
    return None


def kind_from_content(content_type: str | None) -> str | None:
    """Content-type detection; parameters (``; charset=``) are ignored."""
    if not content_type:
        return None
    value = content_type.split(";", 1)[0].strip().lower()
    if value in HLS_CONTENT_TYPES:
        return HLS
    if value in DASH_CONTENT_TYPES:
        return DASH
    return None


def detect_kind(url: str, content_type: str | None) -> str | None:
    """Return ``"hls"`` / ``"dash"`` / ``None``: suffix first, content type second."""
    return kind_from_url(url) or kind_from_content(content_type)


def stream_filename(url: str, container: str) -> str:
    """Manifest basename minus its playlist suffix plus ``.ts`` / ``.mp4``."""
    try:
        path = urllib.parse.urlsplit(url).path
    except ValueError:
        path = ""
    name = urllib.parse.unquote(path.rsplit("/", 1)[-1]) or "stream"
    stem = name
    for suffix in (*HLS_SUFFIXES, *DASH_SUFFIXES):
        if stem.lower().endswith(suffix):
            stem = stem[: -len(suffix)]
            break
    else:
        dot = stem.rfind(".")
        stem = stem[:dot] if dot > 0 else stem
    return sanitize_filename(stem or "stream") + (".mp4" if container == "mp4" else ".ts")


def _urljoin(base: str, uri: str) -> str:
    """Resolve a manifest URI reference against the manifest's own URL."""
    return urllib.parse.urljoin(base, uri)


def _attrs(line: str) -> dict[str, str]:
    return {m.group(1).upper(): (m.group(3) if m.group(3) is not None else m.group(2))
            for m in _ATTR_RE.finditer(line)}


def _decode_manifest_bytes(body: bytes, url: str) -> str:
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError:
        # UTF-16 turns up in the wild; anything else is not a manifest we can parse.
        for encoding in ("utf-16", "latin-1"):
            try:
                return body.decode(encoding)
            except (UnicodeDecodeError, LookupError):
                continue
    raise PermanentError(f"The manifest at {url} is not valid text")  # pragma: no cover


# --------------------------------------------------------------------- HLS

def parse_hls_master(text: str, base: str) -> list[HlsVariant]:
    """Parse ``#EXT-X-STREAM-INF`` renditions from a master playlist."""
    variants: list[HlsVariant] = []
    pending: tuple[int, str] | None = None
    for raw in text.splitlines():
        line = raw.strip()
        match = _STREAM_INF_RE.match(line)
        if match:
            attrs = _attrs(match.group(1))
            bandwidth = attrs.get("BANDWIDTH") or attrs.get("AVERAGE-BANDWIDTH") or "0"
            try:
                rate = int(bandwidth)
            except ValueError:
                rate = 0
            pending = (rate, attrs.get("CODECS", ""))
            continue
        if not line or line.startswith("#"):
            continue
        if pending is not None:
            rate, codecs = pending
            variants.append(HlsVariant(uri=_urljoin(base, line), bandwidth=rate,
                                       codecs=codecs))
            pending = None
    return variants


def select_variant(variants: Sequence[HlsVariant]) -> HlsVariant:
    """Highest BANDWIDTH; on a tie the first in playlist order wins.

    When tied variants carry different codecs, the first is the broadcaster's own
    preference order, and it is the one every player would pick too, so we keep it.
    """
    if not variants:
        raise PermanentError("The HLS master playlist lists no variants")
    best = variants[0]
    for variant in variants[1:]:
        if variant.bandwidth > best.bandwidth:
            best = variant
    return best


def parse_hls_media(text: str, base: str) -> tuple[StreamSegment, ...]:
    """Parse media segments from an HLS media playlist, applying the refusal rules."""
    segments: list[StreamSegment] = []
    saw_endlist = False
    pending_range: tuple[int, int | None] | None = None
    last_uri: StreamSegment | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if _KEY_RE.match(line):
            method = _attrs(_KEY_RE.match(line).group(1)).get("METHOD", "NONE").upper()
            if method != "NONE":
                # METHOD=SAMPLE-AES is covered by the same sentence: stdlib has no AES,
                # so neither flavour can be decrypted.
                raise PermanentError(ENCRYPTED_MESSAGE)
            continue
        if line.upper().startswith("#EXT-X-MAP"):
            raise PermanentError(
                "This stream packs fragmented MP4 inside HLS; AM Downloader cannot "
                "write that container.")
        if _BYTERANGE_RE.match(line):
            match = _BYTERANGE_RE.match(line)
            length = int(match.group(1))
            offset = int(match.group(2)) if match.group(2) is not None else None
            pending_range = (length, offset)
            continue
        if line.upper().startswith("#EXT-X-ENDLIST"):
            saw_endlist = True
            continue
        # EXT-X-DISCONTINUITY (and every other tag line) is accepted and ignored:
        # concatenating across a discontinuity is exactly what the media decoder does.
        if not line or line.startswith("#"):
            continue
        seg: StreamSegment
        if pending_range is not None:
            length, offset = pending_range
            if offset is None:
                if last_uri is None or last_uri.end is None:
                    offset = 0
                else:
                    offset = last_uri.end + 1
            segment = StreamSegment(url=_urljoin(base, line),
                                    start=offset, end=offset + length - 1)
            pending_range = None
        else:
            segment = StreamSegment(url=_urljoin(base, line))
        segments.append(segment)
        last_uri = segment
    # A trailing BYTERANGE with no following URI chopped the previous URI: replace it.
    if pending_range is not None and last_uri is not None and last_uri.start is None:
        length, offset = pending_range
        segments[-1] = StreamSegment(url=last_uri.url,
                                     start=offset or 0, end=(offset or 0) + length - 1)
    if not saw_endlist:
        raise PermanentError(LIVE_MESSAGE)
    if not segments:
        raise PermanentError("The HLS playlist contains no media segments")
    return tuple(segments)


def parse_hls(text: str, base: str, read: Callable[[str], str]) -> StreamPlan:
    """Build a :class:`StreamPlan` from an HLS document (master or media).

    *read* fetches one URL's body as text (master playlists need the variant
    playlist).  The planner injects its own network reader; tests inject a fake.
    """
    if _STREAM_INF_RE.search(text):
        variant = select_variant(parse_hls_master(text, base))
        media_text = read(variant.uri)
        playlist_url = variant.uri
    else:
        media_text = text
        playlist_url = base
    segments = parse_hls_media(media_text, playlist_url)
    return StreamPlan(
        kind=HLS,
        manifest_url=base,
        playlist_url=playlist_url,
        segments=segments,
        init=None,
        container="ts",
        filename=stream_filename(base, "ts"),
    )


# --------------------------------------------------------------------- DASH

def _local(tag: str) -> str:
    return _DASH_NS_RE.sub("", tag)


def _children(element: ET.Element, name: str) -> list[ET.Element]:
    return [child for child in element if _local(child.tag) == name]


def _child(element: ET.Element, name: str) -> ET.Element | None:
    found = _children(element, name)
    return found[0] if found else None


def _dash_base(element: ET.Element, inherited: str) -> str:
    """Chain one MPD element's BaseURL(s) onto an inherited base."""
    base = inherited
    attr = element.attrib.get("baseURL")
    if attr:
        base = _urljoin(base, attr)
    for child in _children(element, "BaseURL"):
        if child.text and child.text.strip():
            base = _urljoin(base, child.text.strip())
            break
    return base


def _iso8601_seconds(value: str | None) -> float | None:
    if not value:
        return None
    match = _ISO_DURATION_RE.match(value.strip())
    if not match or value.strip() in ("", "P"):
        return None
    years, months, days, hours, minutes, seconds = match.groups()
    total = 0.0
    total += int(years or 0) * 365 * 86400
    total += int(months or 0) * 30 * 86400
    total += int(days or 0) * 86400
    total += int(hours or 0) * 3600
    total += int(minutes or 0) * 60
    total += float(seconds or 0)
    return total


def _expand_template(template: str, *, number: int | None = None,
                     time: int | None = None, bandwidth: int | None = None,
                     representation_id: str = "") -> str:
    """Substitute the standard DASH template tokens ($Number$, $Time$, ...)."""

    def _number(match: re.Match[str]) -> str:
        if number is None:
            raise PermanentError("DASH segment template uses $Number$ without a number")
        width = match.group(1)
        return f"{number:0{int(width)}}".zfill(int(width)) if width else str(number)

    out = re.sub(r"\$Number(?:%0(\d+)d)?\$", _number, template)
    if time is not None:
        out = out.replace("$Time$", str(time))
    elif "$Time$" in out:
        raise PermanentError("DASH segment template uses $Time$ without a timeline")
    if bandwidth is not None:
        out = out.replace("$Bandwidth$", str(bandwidth))
    out = out.replace("$RepresentationID$", representation_id)
    return out.replace("$$", "$")


def _template_times(template: ET.Element) -> list[int]:
    """The $Time$ values from a SegmentTimeline, in order."""
    timeline = _child(template, "SegmentTimeline")
    if timeline is None:
        raise PermanentError("DASH $Time$ templates need a SegmentTimeline")
    times: list[int] = []
    current: int | None = None
    for entry in _children(timeline, "S"):
        t = entry.attrib.get("t")
        d_raw = entry.attrib.get("d")
        if d_raw is None:
            raise PermanentError("DASH SegmentTimeline entry without @d")
        d = int(d_raw)
        if t is not None:
            current = int(t)
        if current is None:
            # Spec: @t defaults to the Period start time, and multi-period MPDs
            # are refused above, so the only period starts at media time 0.
            current = 0
        r_raw = entry.attrib.get("r")
        repeats = int(r_raw) if r_raw is not None else 0
        if repeats == -1:
            raise PermanentError(
                "DASH SegmentTimeline open-ended repeats are not supported")
        for _ in range(repeats + 1):
            times.append(current)
            current += d
    return times


def _number_range(template: ET.Element, bandwidth: int | None,
                  representation_id: str, mpd_duration: float | None) -> list[int]:
    """The $Number$ sequence for a SegmentTemplate."""
    start = int(template.attrib.get("startNumber", "1"))
    end_raw = template.attrib.get("endNumber")
    if end_raw is not None:
        end = int(end_raw)
    else:
        duration_raw = template.attrib.get("duration")
        timescale = int(template.attrib.get("timescale", "1"))
        if duration_raw is None or mpd_duration is None:
            raise PermanentError(
                "DASH cannot derive the segment count from this SegmentTemplate")
        # ceil, and int(): @mediaPresentationDuration parses to a float.
        count = max(0, int(-(-(mpd_duration * timescale) // int(duration_raw))))
        end = start + count - 1
    if end < start:
        return []
    return list(range(start, end + 1))


def _media_range(value: str | None) -> tuple[int, int] | None:
    if not value:
        return None
    try:
        start_s, _, end_s = value.partition("-")
        start = int(start_s)
    except ValueError:
        return None
    if not end_s:
        return (start, None)
    try:
        return (start, int(end_s))
    except ValueError:
        return None


def _rep_addressing(rep: ET.Element, aset: ET.Element) -> tuple[ET.Element | None,
                                                                ET.Element | None,
                                                                ET.Element | None]:
    """(SegmentTemplate, SegmentList, SegmentBase) with Representation-level priority.

    ``None`` checks are explicit: a childless element (``<SegmentTemplate/>``) is
    *falsy* in ElementTree, so ``or`` would silently skip a real node.
    """
    template = _child(rep, "SegmentTemplate")
    if template is None:
        template = _child(aset, "SegmentTemplate")
    seg_list = _child(rep, "SegmentList")
    if seg_list is None:
        seg_list = _child(aset, "SegmentList")
    seg_base = _child(rep, "SegmentBase")
    if seg_base is None:
        seg_base = _child(aset, "SegmentBase")
    return template, seg_list, seg_base


def _rep_kind(rep: ET.Element, aset: ET.Element) -> str:
    value = (rep.attrib.get("mimeType") or aset.attrib.get("mimeType")
             or aset.attrib.get("contentType") or "").lower()
    if "/" in value:
        return value.split("/", 1)[0]
    return value


def _dash_representation(rep: ET.Element, aset: ET.Element, base: str,
                         mpd_duration: float | None
                         ) -> tuple[StreamSegment | None, tuple[StreamSegment, ...]]:
    """``(init, media)`` for one Representation, or raises with a refusal."""
    template, seg_list, seg_base = _rep_addressing(rep, aset)
    mime = (rep.attrib.get("mimeType") or aset.attrib.get("mimeType") or "").lower()
    rep_base = _dash_base(rep, base)
    bandwidth_raw = rep.attrib.get("bandwidth")
    bandwidth = int(bandwidth_raw) if bandwidth_raw and bandwidth_raw.isdigit() else None
    rep_id = rep.attrib.get("id", "")

    def token(url: str) -> str:
        return _expand_template(url, bandwidth=bandwidth, representation_id=rep_id)

    if template is not None and _child(template, "SegmentTimeline") is not None \
            and "$Time$" in (template.attrib.get("media") or ""):
        init_attr = template.attrib.get("initialization")
        init = StreamSegment(url=_urljoin(rep_base, token(init_attr))) if init_attr else None
        media = template.attrib.get("media", "")
        segments = tuple(
            StreamSegment(url=_urljoin(
                rep_base,
                _expand_template(media, time=t, bandwidth=bandwidth,
                                 representation_id=rep_id)))
            for t in _template_times(template))
        return init, segments

    if template is not None and _NUMBER_TOKEN_RE.search(template.attrib.get("media") or ""):
        init_attr = template.attrib.get("initialization")
        init = None
        if init_attr:
            init_url = _urljoin(rep_base, _expand_template(
                init_attr, number=1, bandwidth=bandwidth,
                representation_id=rep_id))
            init = StreamSegment(url=init_url)
        media = template.attrib.get("media", "")
        segments = tuple(
            StreamSegment(url=_urljoin(
                rep_base,
                _expand_template(media, number=n, bandwidth=bandwidth,
                                 representation_id=rep_id)))
            for n in _number_range(template, bandwidth, rep_id, mpd_duration))
        return init, segments

    if seg_list is not None:
        urls = _children(seg_list, "SegmentURL")
        init_attr = seg_list.attrib.get("initialization") or (
            _child(seg_list, "Initialization") is not None
            and _child(seg_list, "Initialization").attrib.get("sourceURL", ""))
        init: StreamSegment | None = None
        if isinstance(init_attr, str) and init_attr:
            init = StreamSegment(url=_urljoin(rep_base, init_attr))
        segments = tuple(
            StreamSegment(url=_urljoin(rep_base, entry.attrib.get("media", "")),
                          start=(_media_range(entry.attrib.get("mediaRange")) or (None, None))[0],
                          end=(_media_range(entry.attrib.get("mediaRange")) or (None, None))[1])
            for entry in urls if entry.attrib.get("media"))
        return init, segments

    if seg_base is not None or rep.attrib.get("range"):
        init = None
        init_node = _child(seg_base, "Initialization") if seg_base is not None else None
        init_attr = (init_node.attrib.get("sourceURL") if init_node is not None else None) \
            or (seg_base.attrib.get("initialization") if seg_base is not None else None)
        if init_attr:
            start, end = (_media_range(seg_base.attrib.get("initializationRange"))
                          or (None, None)) if seg_base is not None else (None, None)
            init = StreamSegment(url=_urljoin(rep_base, init_attr), start=start, end=end)
        media_url = rep.attrib.get("baseURL") or rep.attrib.get("sourceURL") or ""
        if not media_url and seg_base is not None:
            media_url = seg_base.attrib.get("sourceURL") or ""
        if not media_url:
            # SegmentBase with no extra URL: the Representation's own base URL is the file.
            media_url = rep_base
        start, end = _media_range(rep.attrib.get("range")) or (
            _media_range(seg_base.attrib.get("mediaRange")) if seg_base is not None else None) or (None, None)
        return init, (StreamSegment(url=_urljoin(rep_base, media_url),
                                    start=start, end=end)
                      if (start is not None or media_url != rep_base)
                      else StreamSegment(url=rep_base),)

    raise PermanentError("This stream uses segment addressing AM Downloader cannot follow")


def parse_dash(text: str, base: str) -> StreamPlan:
    """Build a :class:`StreamPlan` from an MPD document."""
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise PermanentError(f"The DASH manifest is not well-formed XML ({exc.msg})") from exc
    if root.attrib.get("type", "static").lower() == "dynamic":
        raise PermanentError(LIVE_MESSAGE)
    mpd_base = _dash_base(root, base)
    mpd_duration = _iso8601_seconds(root.attrib.get("mediaPresentationDuration"))

    periods = _children(root, "Period")
    if len(periods) > 1:
        raise PermanentError(
            "This stream has multiple periods, which AM Downloader cannot stitch.")
    period = periods[0] if periods else root
    period_base = _dash_base(period, mpd_base)

    sets = _children(period, "AdaptationSet")
    if not sets:
        # Representations may hang directly off the Period in simple manifests.
        direct = _children(period, "Representation")
        if direct:
            synth = ET.Element("AdaptationSet")
            for rep in direct:
                synth.append(rep)
            sets = [synth]
    if not sets:
        raise PermanentError("The DASH manifest contains no representations")

    media_sets: list[tuple[ET.Element, ET.Element]] = []  # (adaptation set, representation)
    kinds: set[str] = set()
    for aset in sets:
        reps = _children(aset, "Representation")
        if not reps:
            continue
        chosen = max(reps, key=lambda rep: int(rep.attrib.get("bandwidth") or 0))
        media_sets.append((aset, chosen))
        kind = _rep_kind(chosen, aset)
        if kind in ("audio", "video"):
            kinds.add(kind)
    if "audio" in kinds and "video" in kinds:
        raise PermanentError(MUXING_MESSAGE)
    preferred = [pair for pair in media_sets if _rep_kind(pair[1], pair[0]) == "video"]
    aset, rep = (preferred[0] if preferred else media_sets[0])

    set_base = _dash_base(aset, period_base)
    init, segments = _dash_representation(rep, aset, set_base, mpd_duration)
    if not segments:
        raise PermanentError("The DASH manifest contains no media segments")

    mime = (rep.attrib.get("mimeType") or aset.attrib.get("mimeType") or "").lower()
    if mime.startswith("video/mp2t"):
        container = "ts"
    elif mime.startswith("video/mp4") or mime.startswith("audio/mp4"):
        # Rule: DASH writes .mp4 only with an init segment plus fMP4 media.
        if init is None:
            raise PermanentError(
                "This DASH stream has no init segment, so AM Downloader cannot write "
                "it as MP4.")
        container = "mp4"
    else:
        raise PermanentError(
            f"This stream's media format ({mime or 'unlabelled'}) cannot be written "
            "as a single file by AM Downloader.")
    return StreamPlan(
        kind=DASH,
        manifest_url=base,
        playlist_url=base,
        segments=segments,
        init=init,
        container=container,
        filename=stream_filename(base, container),
    )


def parse_dash_document(text: str, base: str) -> StreamPlan:
    """Alias kept for symmetry with :func:`parse_hls` (no variant fetch needed)."""
    return parse_dash(text, base)


# --------------------------------------------------------------------- checkpoint

def stream_paths(part: os.PathLike[str] | str) -> tuple[Path, Path]:
    """``(spool directory, checkpoint file)`` derived from the part-file path.

    Both hang off the ``*.amdl-part`` path so they are invisible next to the
    finished file and are swept with the part file by the existing cleanup rules.
    """
    base = Path(str(part))
    return base.parent / (base.name + ".stream"), Path(str(base) + ".stream.json")


def spool_part_path(spool_dir: Path, index: int) -> Path:
    """The spool file holding output bytes for one part (init included) index."""
    return spool_dir / f"part-{index:06d}.bin"


def save_checkpoint(path: Path, digest: str, done: dict[int, int]) -> None:
    """Atomically write ``{index: bytes}`` for every completed part."""
    payload = json.dumps({"version": CHECKPOINT_VERSION, "digest": digest,
                          "done": {str(index): int(size) for index, size in done.items()}},
                         sort_keys=True)
    tmp = Path(str(path) + ".tmp")
    path.parent.mkdir(parents=True, exist_ok=True)
    with tmp.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def load_checkpoint(path: Path, digest: str) -> dict[int, int]:
    """Return the recorded parts for *digest*; ``{}`` when absent, corrupt or stale.

    The caller must still verify each spool file exists with the recorded size
    before trusting an entry (a crash between replace and checkpoint write).
    """
    try:
        with path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or data.get("digest") != digest \
            or data.get("version") != CHECKPOINT_VERSION:
        return {}
    done_raw = data.get("done")
    if not isinstance(done_raw, dict):
        return {}
    done: dict[int, int] = {}
    for key, value in done_raw.items():
        try:
            done[int(key)] = int(value)
        except (TypeError, ValueError):
            return {}
    return done


def clear_stream_state(part: os.PathLike[str] | str) -> None:
    """Delete the checkpoint and spool files for one download (idempotent)."""
    import shutil

    spool_dir, checkpoint_path = stream_paths(part)
    try:
        checkpoint_path.unlink()
    except FileNotFoundError:
        pass
    shutil.rmtree(spool_dir, ignore_errors=True)


__all__ = [
    "CHECKPOINT_EVERY",
    "DASH",
    "ENCRYPTED_MESSAGE",
    "HLS",
    "LIVE_MESSAGE",
    "MAX_MANIFEST_BYTES",
    "MUXING_MESSAGE",
    "StreamPlan",
    "StreamSegment",
    "clear_stream_state",
    "detect_kind",
    "kind_from_content",
    "kind_from_url",
    "load_checkpoint",
    "parse_dash",
    "parse_hls",
    "parse_hls_master",
    "parse_hls_media",
    "save_checkpoint",
    "select_variant",
    "spool_part_path",
    "stream_filename",
    "stream_paths",
]
