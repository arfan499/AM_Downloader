"""Unit tests for the VOD playlist module (engine.playlist).

Hermetic: the parsers take manifest text directly; no network.  Covers
detection precedence, HLS master/media parsing, DASH addressing modes,
the refusal taxonomy with the exact user-facing sentences, URL
resolution, checkpoint round-trips, and output naming.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from amdownloader.engine import playlist
from amdownloader.engine.errors import PermanentError
from amdownloader.engine.playlist import (
    CHECKPOINT_VERSION,
    DASH,
    ENCRYPTED_MESSAGE,
    HLS,
    LIVE_MESSAGE,
    MUXING_MESSAGE,
    StreamPlan,
    StreamSegment,
    clear_stream_state,
    detect_kind,
    kind_from_content,
    kind_from_url,
    load_checkpoint,
    parse_dash,
    parse_hls,
    parse_hls_master,
    parse_hls_media,
    save_checkpoint,
    select_variant,
    spool_part_path,
    stream_filename,
    stream_paths,
)

HLS_FMP4_MESSAGE = ("This stream packs fragmented MP4 inside HLS; AM Downloader "
                    "cannot write that container.")


class DetectKindTests(unittest.TestCase):
    def test_suffix_wins_over_content_type(self):
        self.assertEqual(detect_kind("http://x/a.m3u8", "text/html"), HLS)
        self.assertEqual(detect_kind("http://x/a.mpd?q=1", "application/json"), DASH)

    def test_content_type_when_suffix_says_nothing(self):
        self.assertEqual(kind_from_content("application/vnd.apple.mpegurl; charset=utf-8"),
                         HLS)
        self.assertEqual(kind_from_content("application/x-mpegURL"), HLS)
        self.assertEqual(kind_from_content("audio/mpegurl"), HLS)
        self.assertEqual(kind_from_content("application/dash+xml"), DASH)
        self.assertIsNone(kind_from_content("text/plain"))

    def test_suffix_ignores_query_and_case(self):
        self.assertEqual(kind_from_url("http://x/dir/A.M3U8?tok=1"), HLS)
        self.assertEqual(kind_from_url("http://x/a.mpd"), DASH)

    def test_not_a_stream(self):
        self.assertIsNone(detect_kind("http://x/setup.exe", "application/octet-stream"))
        self.assertIsNone(detect_kind("http://x/a.m3u8.bak", ""))


class HlsMediaTests(unittest.TestCase):
    def test_basic_relative_and_query_strings(self):
        text = ("#EXTM3U\n#EXT-X-TARGETDURATION:10\n#EXTINF:10.0,\nseg-0.ts\n"
                "#EXTINF:10.0,\nseg-1.ts?token=abc\n#EXT-X-ENDLIST\n")
        segments = parse_hls_media(text, "http://cdn.example/v/p.m3u8")
        self.assertEqual(len(segments), 2)
        self.assertEqual(segments[0].url, "http://cdn.example/v/seg-0.ts")
        self.assertEqual(segments[1].url, "http://cdn.example/v/seg-1.ts?token=abc")
        self.assertIsNone(segments[0].size)

    def test_absolute_and_scheme_relative_urls(self):
        text = ("#EXTM3U\n#EXTINF:5,\nhttps://other.host/abs.ts\n"
                "#EXTINF:5,\n//cdn.host/scheme.ts\n#EXT-X-ENDLIST\n")
        segments = parse_hls_media(text, "http://a.example/v/p.m3u8?k=1")
        self.assertEqual(segments[0].url, "https://other.host/abs.ts")
        self.assertEqual(segments[1].url, "http://cdn.host/scheme.ts")

    def test_byterange_explicit_offsets_and_sizes(self):
        text = ("#EXTM3U\n"
                "#EXT-X-BYTERANGE:1000@0\n#EXTINF:5,\nbig.ts\n"
                "#EXT-X-BYTERANGE:500@1000\n#EXTINF:5,\nbig.ts\n"
                "#EXTINF:5,\nwhole.ts\n"  # no tag: whole file, size unknown
                "#EXT-X-ENDLIST\n")
        segments = parse_hls_media(text, "http://x/p.m3u8")
        self.assertEqual((segments[0].start, segments[0].end), (0, 999))
        self.assertEqual(segments[0].size, 1000)
        self.assertEqual((segments[1].start, segments[1].end), (1000, 1499))
        self.assertIsNone(segments[2].start)
        self.assertIsNone(segments[2].size)

    def test_byterange_without_offset_chains_after_previous(self):
        text = ("#EXTM3U\n"
                "#EXT-X-BYTERANGE:1000@0\n"
                "big.ts\n"
                "#EXT-X-BYTERANGE:500\n"
                "big.ts\n"
                "#EXT-X-ENDLIST\n")
        segments = parse_hls_media(text, "http://x/p.m3u8")
        self.assertEqual((segments[1].start, segments[1].end), (1000, 1499))

    def test_live_refused_when_no_endlist(self):
        text = "#EXTM3U\n#EXTINF:5,\na.ts\n"  # no ENDLIST
        with self.assertRaises(PermanentError) as ctx:
            parse_hls_media(text, "http://x/p.m3u8")
        self.assertEqual(str(ctx.exception), LIVE_MESSAGE)

    def test_empty_playlist_refused(self):
        with self.assertRaises(PermanentError) as ctx:
            parse_hls_media("#EXTM3U\n#EXT-X-ENDLIST\n", "http://x/p.m3u8")
        self.assertEqual(str(ctx.exception), "The HLS playlist contains no media segments")

    def test_aes128_key_refused(self):
        text = ("#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI=\"https://k/key\"\n"
                "#EXTINF:5,\na.ts\n#EXT-X-ENDLIST\n")
        with self.assertRaises(PermanentError) as ctx:
            parse_hls_media(text, "http://x/p.m3u8")
        self.assertEqual(str(ctx.exception), ENCRYPTED_MESSAGE)

    def test_sample_aes_also_refused(self):
        text = ("#EXTM3U\n#EXT-X-KEY:METHOD=SAMPLE-AES,URI=\"k\"\n"
                "#EXTINF:5,\na.ts\n#EXT-X-ENDLIST\n")
        with self.assertRaises(PermanentError) as ctx:
            parse_hls_media(text, "http://x/p.m3u8")
        self.assertEqual(str(ctx.exception), ENCRYPTED_MESSAGE)

    def test_method_none_allowed(self):
        text = ("#EXTM3U\n#EXT-X-KEY:METHOD=NONE\n"
                "#EXTINF:5,\na.ts\n#EXT-X-ENDLIST\n")
        self.assertEqual(len(parse_hls_media(text, "http://x/p.m3u8")), 1)

    def test_ext_x_map_refused(self):
        text = ("#EXTM3U\n#EXT-X-MAP:URI=\"init.mp4\"\n"
                "#EXTINF:5,\na.m4s\n#EXT-X-ENDLIST\n")
        with self.assertRaises(PermanentError) as ctx:
            parse_hls_media(text, "http://x/p.m3u8")
        self.assertEqual(str(ctx.exception), HLS_FMP4_MESSAGE)

    def test_discontinuity_and_other_tags_accepted(self):
        text = ("#EXTM3U\n#EXT-X-DISCONTINUITY\n#EXT-X-PROGRAM-DATE-TIME:2020-01-01T00:00:00Z\n"
                "#EXTINF:5,\na.ts\n#EXT-X-DISCONTINUITY\n#EXTINF:5,\na.ts\n#EXT-X-ENDLIST\n")
        segments = parse_hls_media(text, "http://x/p.m3u8")
        self.assertEqual(len(segments), 2)
        plan = parse_hls(text, "http://x/p.m3u8", lambda uri: text)
        self.assertEqual(len(plan.parts()), 2)
        self.assertEqual(plan.digest,
                         parse_hls(text, "http://x/p.m3u8",
                                   lambda uri: text).digest)


class HlsMasterTests(unittest.TestCase):
    MASTER = ("#EXTM3U\n"
              "#EXT-X-STREAM-INF:BANDWIDTH=100000,RESOLUTION=640x360\n"
              "low.m3u8\n"
              "#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1920x1080\n"
              "hi.m3u8\n"
              "#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1280x720\n"
              "tie.m3u8\n")

    def test_master_variant_order_and_urls(self):
        variants = parse_hls_master(self.MASTER, "http://x/v/master.m3u8")
        self.assertEqual([v.uri for v in variants],
                         ["http://x/v/low.m3u8", "http://x/v/hi.m3u8",
                          "http://x/v/tie.m3u8"])
        self.assertEqual([v.bandwidth for v in variants], [100000, 5000000, 5000000])

    def test_select_variant_highest_bandwidth_tie_first(self):
        variants = parse_hls_master(self.MASTER, "http://x/master.m3u8")
        self.assertEqual(select_variant(variants).uri, "http://x/hi.m3u8")

    def test_select_variant_empty_refused(self):
        with self.assertRaises(PermanentError):
            select_variant([])

    def test_parse_hls_follows_master_playlist(self):
        calls = []

        def reader(url):
            calls.append(url)
            return "#EXTM3U\n#EXTINF:5,\na.ts\n#EXT-X-ENDLIST\n"

        plan = parse_hls(self.MASTER, "http://x/master.m3u8", reader)
        self.assertEqual(calls, ["http://x/hi.m3u8"])
        self.assertEqual(plan.kind, HLS)
        self.assertEqual(plan.playlist_url, "http://x/hi.m3u8")
        self.assertEqual(plan.segments[0].url, "http://x/a.ts")
        self.assertEqual(plan.filename, "master.ts")
        self.assertEqual(plan.container, "ts")
        self.assertIsNone(plan.total_bytes)

    def test_media_playlist_input_needs_no_reader(self):
        text = "#EXTM3U\n#EXTINF:5,\na.ts\n#EXT-X-ENDLIST\n"
        plan = parse_hls(text, "http://x/media.m3u8",
                         lambda uri: self.fail("must not fetch"))
        self.assertEqual(plan.playlist_url, "http://x/media.m3u8")

    def test_average_bandwidth_fallback(self):
        text = ("#EXTM3U\n"
                "#EXT-X-STREAM-INF:AVERAGE-BANDWIDTH=200000\n"
                "a.m3u8\n"
                "#EXT-X-STREAM-INF:BANDWIDTH=1000\n"
                "b.m3u8\n")
        variants = parse_hls_master(text, "http://x/m.m3u8")
        self.assertEqual([v.bandwidth for v in variants], [200000, 1000])


def mpd(body: str, attrs: str = "") -> str:
    return ('<?xml version="1.0"?>\n'
            '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" '
            'profiles="urn:mpeg:dash:profile:isoff-on-demand:2011" ' + attrs +
            'mediaPresentationDuration="PT1M0S">\n' + body + "\n</MPD>\n")


class DashTemplateTests(unittest.TestCase):
    def test_segment_template_number(self):
        body = ("<Period>\n <AdaptationSet contentType=\"video\">\n"
                "  <Representation id=\"v\" bandwidth=\"2000000\" mimeType=\"video/mp4\">\n"
                "   <BaseURL>v/</BaseURL>\n"
                "   <SegmentTemplate initialization=\"init.mp4\" "
                "media=\"seg-$Number$.m4s\" startNumber=\"1\" duration=\"24000\" "
                "timescale=\"24000\"/>\n"
                "  </Representation>\n </AdaptationSet>\n</Period>")
        plan = parse_dash(mpd(body), "http://x/p.mpd")
        parts = plan.parts()
        self.assertEqual(len(parts), 61)  # 60 media segments plus the init segment
        self.assertEqual(parts[0].url, "http://x/v/init.mp4")
        self.assertEqual(parts[1].url, "http://x/v/seg-1.m4s")
        self.assertEqual(parts[-1].url, "http://x/v/seg-60.m4s")
        self.assertEqual(plan.container, "mp4")
        self.assertEqual(plan.filename, "p.mp4")
        self.assertIs(plan.init, parts[0])

    def test_end_number_wins_over_duration_math(self):
        body = ("<Period><AdaptationSet><Representation id=\"v\" bandwidth=\"1\" "
                "mimeType=\"video/mp4\"><SegmentTemplate initialization=\"i.mp4\" "
                "media=\"s$Number$.m4s\" startNumber=\"0\" endNumber=\"2\" "
                "duration=\"1\" timescale=\"1\"/></Representation></AdaptationSet>"
                "</Period>")
        plan = parse_dash(mpd(body), "http://x/p.mpd")
        self.assertEqual([p.url.rsplit("/", 1)[-1] for p in plan.parts()],
                         ["i.mp4", "s0.m4s", "s1.m4s", "s2.m4s"])

    def test_number_without_end_or_duration_refused(self):
        body = ("<Period><AdaptationSet><Representation id=\"v\" bandwidth=\"1"
                "\" mimeType=\"video/mp4\"><SegmentTemplate initialization=\"i\" "
                "media=\"s$Number$.m4s\"/></Representation></AdaptationSet></Period>")
        with self.assertRaises(PermanentError) as ctx:
            parse_dash(mpd(body), "http://x/p.mpd")
        self.assertEqual(str(ctx.exception),
                         "DASH cannot derive the segment count from this SegmentTemplate")

    def test_segment_template_time_with_timeline(self):
        body = ("<Period>\n <AdaptationSet mimeType=\"video/mp4\">\n"
                "  <Representation id=\"v\" bandwidth=\"1\">\n"
                "   <SegmentTemplate initialization=\"i.mp4\" media=\"s-$Time$.m4s\">\n"
                "    <SegmentTimeline>\n     <S d=\"48000\" r=\"1\"/>\n"
                "     <S t=\"144000\" d=\"48000\"/>\n    </SegmentTimeline>\n"
                "   </SegmentTemplate>\n  </Representation>\n </AdaptationSet>\n</Period>")
        plan = parse_dash(mpd(body), "http://x/p.mpd")
        urls = [p.url for p in plan.parts()]
        self.assertEqual(urls, ["http://x/i.mp4", "http://x/s-0.m4s",
                                "http://x/s-48000.m4s", "http://x/s-144000.m4s"])

    def test_time_without_timeline_refused(self):
        # A media template mixing both tokens is taken as a $Number$ template
        # (there is no SegmentTimeline), and the leftover $Time$ then refuses.
        body = ("<Period><AdaptationSet><Representation id=\"v\" bandwidth=\"1\" "
                "mimeType=\"video/mp4\"><SegmentTemplate initialization=\"i\" "
                "media=\"s$Number$-$Time$.m4s\" startNumber=\"1\" endNumber=\"2\"/>"
                "</Representation></AdaptationSet></Period>")
        with self.assertRaises(PermanentError) as ctx:
            parse_dash(mpd(body), "http://x/p.mpd")
        self.assertEqual(str(ctx.exception),
                         "DASH segment template uses $Time$ without a timeline")

    def test_zero_number_substitution(self):
        body = ("<Period><AdaptationSet><Representation id=\"v\" bandwidth=\"1\" "
                "mimeType=\"video/mp4\"><SegmentTemplate initialization=\"i.mp4\" "
                "media=\"seg$Number%05d$.m4s\" startNumber=\"1\" endNumber=\"1\"/>"
                "</Representation></AdaptationSet></Period>")
        plan = parse_dash(mpd(body), "http://x/p.mpd")
        self.assertEqual(plan.parts()[1].url, "http://x/seg00001.m4s")

    def test_representation_id_and_bandwidth_tokens(self):
        body = ("<Period><AdaptationSet><Representation id=\"hd\" bandwidth=\"555\" "
                "mimeType=\"video/mp4\"><SegmentTemplate initialization=\"i-$RepresentationID$.mp4\" "
                "media=\"s-$Number$-$Bandwidth$.m4s\" startNumber=\"0\" endNumber=\"0\"/>"
                "</Representation></AdaptationSet></Period>")
        plan = parse_dash(mpd(body), "http://x/p.mpd")
        urls = [p.url for p in plan.parts()]
        self.assertEqual(urls[0], "http://x/i-hd.mp4")
        self.assertEqual(urls[1], "http://x/s-0-555.m4s")


class DashListAndBaseTests(unittest.TestCase):
    def test_segment_list(self):
        body = ("<Period>\n <AdaptationSet>\n"
                "  <Representation id=\"v\" bandwidth=\"1\" mimeType=\"video/mp4\">\n"
                "   <SegmentList>\n"
                "    <Initialization sourceURL=\"init.mp4\"/>\n"
                "    <SegmentURL media=\"a.m4s\"/>\n"
                "    <SegmentURL media=\"b.m4s\" mediaRange=\"1000-1999\"/>\n"
                "   </SegmentList>\n"
                "  </Representation>\n </AdaptationSet>\n</Period>")
        plan = parse_dash(mpd(body), "http://x/p.mpd")
        parts = plan.parts()
        self.assertEqual([p.url for p in parts],
                         ["http://x/init.mp4", "http://x/a.m4s", "http://x/b.m4s"])
        self.assertIsNone(parts[1].start)
        self.assertEqual((parts[2].start, parts[2].end), (1000, 1999))

    def test_segment_base_with_ranges(self):
        body = ("<Period><AdaptationSet><Representation id=\"v\" bandwidth=\"1\" "
                "mimeType=\"video/mp4\">"
                "<SegmentBase sourceURL=\"media.mp4\" mediaRange=\"1000-1999\" "
                "initialization=\"media.mp4\" initializationRange=\"0-999\"/>"
                "</Representation></AdaptationSet></Period>")
        plan = parse_dash(mpd(body), "http://x/p.mpd")
        parts = plan.parts()
        self.assertEqual((parts[0].start, parts[0].end), (0, 999))
        self.assertEqual((parts[1].start, parts[1].end), (1000, 1999))
        self.assertEqual(plan.total_bytes, 1000 + 1000)

    def test_base_url_chaining(self):
        body = ("<Period><AdaptationSet>"
                "<Representation id=\"v\" bandwidth=\"1\" mimeType=\"video/mp4\">"
                "<SegmentTemplate initialization=\"i.mp4\" media=\"s$Number$.m4s\" "
                "startNumber=\"0\" endNumber=\"0\"/></Representation>"
                "</AdaptationSet></Period>")
        text = ('<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" '
                'mediaPresentationDuration="PT10S">'
                '<BaseURL>https://cdn.host/dir/</BaseURL>' + body + "</MPD>")
        plan = parse_dash(text, "http://x/p.mpd")
        urls = [p.url for p in plan.parts()]
        self.assertEqual(urls, ["https://cdn.host/dir/i.mp4",
                                "https://cdn.host/dir/s0.m4s"])


class DashRefusalTests(unittest.TestCase):
    VIDEO = ("<AdaptationSet><Representation id=\"v\" bandwidth=\"10\" "
             "mimeType=\"video/mp4\"><SegmentTemplate initialization=\"i.mp4\" "
             "media=\"s$Number$.m4s\" startNumber=\"1\" endNumber=\"2\"/>"
             "</Representation></AdaptationSet>")
    AUDIO = ("<AdaptationSet><Representation id=\"a\" bandwidth=\"5\" "
             "mimeType=\"audio/mp4\"><SegmentTemplate initialization=\"ia.mp4\" "
             "media=\"a$Number$.m4s\" startNumber=\"1\" endNumber=\"2\"/>"
             "</Representation></AdaptationSet>")

    def test_dynamic_mpd_is_live(self):
        with self.assertRaises(PermanentError) as ctx:
            parse_dash(mpd("<Period>" + self.VIDEO + "</Period>",
                           attrs='type="dynamic" '), "http://x/p.mpd")
        self.assertEqual(str(ctx.exception), LIVE_MESSAGE)

    def test_audio_plus_video_refused_as_muxing(self):
        # Both sets inside one Period: two separate Period elements would be
        # refused earlier as multi-period, not as muxing.
        with self.assertRaises(PermanentError) as ctx:
            parse_dash(mpd("<Period>" + self.VIDEO + self.AUDIO + "</Period>"),
                       "http://x/p.mpd")
        self.assertEqual(str(ctx.exception), MUXING_MESSAGE)

    def test_audio_only_stream_is_downloadable(self):
        plan = parse_dash(mpd("<Period>" + self.AUDIO + "</Period>"), "http://x/p.mpd")
        self.assertEqual(plan.container, "mp4")

    def test_video_preferred_within_one_hybrid_set(self):
        # A single set carrying a video and an audio representation: the highest
        # bandwidth (video) is chosen; the audio rendition is simply not downloaded.
        body = ("<Period><AdaptationSet>"
                "<Representation id=\"v\" bandwidth=\"10\" mimeType=\"video/mp4\">"
                "<SegmentTemplate initialization=\"i.mp4\" media=\"s$Number$.m4s\" "
                "startNumber=\"1\" endNumber=\"1\"/></Representation>"
                "<Representation id=\"a\" bandwidth=\"5\" mimeType=\"audio/mp4\">"
                "<SegmentTemplate initialization=\"i.mp4\" media=\"a$Number$.m4s\" "
                "startNumber=\"1\" endNumber=\"1\"/></Representation>"
                "</AdaptationSet></Period>")
        plan = parse_dash(mpd(body), "http://x/p.mpd")
        self.assertEqual([p.url for p in plan.parts()],
                         ["http://x/i.mp4", "http://x/s1.m4s"])

    def test_multiple_periods_refused(self):
        with self.assertRaises(PermanentError) as ctx:
            parse_dash(mpd("<Period>" + self.VIDEO + "</Period>\n"
                           "<Period>" + self.VIDEO + "</Period>"), "http://x/p.mpd")
        self.assertEqual(str(ctx.exception),
                         "This stream has multiple periods, which AM Downloader cannot stitch.")

    def test_unsupported_segment_addressing(self):
        body = ("<Period><AdaptationSet><Representation id=\"v\" bandwidth=\"1\" "
                "mimeType=\"video/mp4\"/></AdaptationSet></Period>")
        with self.assertRaises(PermanentError) as ctx:
            parse_dash(mpd(body), "http://x/p.mpd")
        self.assertEqual(str(ctx.exception),
                         "This stream uses segment addressing AM Downloader cannot follow")

    def test_mp4_without_init_refused(self):
        body = ("<Period><AdaptationSet><Representation id=\"v\" bandwidth=\"1\" "
                "mimeType=\"video/mp4\"><SegmentTemplate media=\"s$Number$.m4s\" "
                "startNumber=\"1\" endNumber=\"2\"/></Representation></AdaptationSet>"
                "</Period>")
        with self.assertRaises(PermanentError) as ctx:
            parse_dash(mpd(body), "http://x/p.mpd")
        self.assertEqual(str(ctx.exception),
                         "This DASH stream has no init segment, so AM Downloader cannot "
                         "write it as MP4.")

    def test_unwritable_mime_refused(self):
        body = ("<Period><AdaptationSet><Representation id=\"v\" bandwidth=\"1\" "
                "mimeType=\"video/webvtt\"><SegmentTemplate initialization=\"i\" "
                "media=\"s$Number$\" startNumber=\"1\" endNumber=\"2\"/>"
                "</Representation></AdaptationSet></Period>")
        with self.assertRaises(PermanentError) as ctx:
            parse_dash(mpd(body), "http://x/p.mpd")
        self.assertIn("cannot be written", str(ctx.exception))

    def test_mp2t_segments_write_ts(self):
        body = ("<Period><AdaptationSet><Representation id=\"v\" bandwidth=\"1\" "
                "mimeType=\"video/mp2t\"><SegmentTemplate media=\"s$Number$.ts\" "
                "startNumber=\"1\" endNumber=\"2\"/></Representation></AdaptationSet>"
                "</Period>")
        plan = parse_dash(mpd(body), "http://x/p.mpd")
        self.assertEqual(plan.container, "ts")
        self.assertIsNone(plan.init)
        self.assertEqual(plan.filename, "p.ts")

    def test_no_representations(self):
        with self.assertRaises(PermanentError) as ctx:
            parse_dash("<MPD xmlns='urn:mpeg:dash:schema:mpd:2011'/>", "http://x/p.mpd")
        self.assertEqual(str(ctx.exception), "The DASH manifest contains no representations")

    def test_malformed_xml(self):
        with self.assertRaises(PermanentError) as ctx:
            parse_dash("<MPD><Period>", "http://x/p.mpd")
        self.assertIn("not well-formed XML", str(ctx.exception))

    def test_empty_segment_list_after_selection(self):
        body = ("<Period><AdaptationSet><Representation id=\"v\" bandwidth=\"1\" "
                "mimeType=\"video/mp4\"><SegmentList>"
                "<Initialization sourceURL=\"i.mp4\"/></SegmentList>"
                "</Representation></AdaptationSet></Period>")
        with self.assertRaises(PermanentError) as ctx:
            parse_dash(mpd(body), "http://x/p.mpd")
        self.assertEqual(str(ctx.exception), "The DASH manifest contains no media segments")


class StreamPlanTests(unittest.TestCase):
    def test_parts_total_bytes_and_digest(self):
        plan = StreamPlan(
            kind=HLS, manifest_url="m", playlist_url="p",
            segments=(StreamSegment("http://x/a", 0, 99), StreamSegment("http://x/b")),
            container="ts", filename="m.ts")
        self.assertEqual(len(plan.parts()), 2)
        self.assertIsNone(plan.total_bytes)  # second size unknown
        self.assertEqual(len(plan.digest), 64)
        same = StreamPlan(
            kind=HLS, manifest_url="other", playlist_url="q",
            segments=(StreamSegment("http://x/a", 0, 99), StreamSegment("http://x/b")),
            container="ts", filename="other.ts")
        self.assertEqual(plan.digest, same.digest)  # identity is the segment list itself
        changed = StreamPlan(
            kind=HLS, manifest_url="m", playlist_url="p",
            segments=(StreamSegment("http://x/a", 0, 99), StreamSegment("http://x/c")),
            container="ts", filename="m.ts")
        self.assertNotEqual(plan.digest, changed.digest)

    def test_digest_covers_ranges_and_container(self):
        a = StreamPlan(kind=HLS, manifest_url="m", playlist_url="p",
                       segments=(StreamSegment("http://x/a", 0, 99),), container="ts")
        b = StreamPlan(kind=HLS, manifest_url="m", playlist_url="p",
                       segments=(StreamSegment("http://x/a", 0, 98),), container="ts")
        c = StreamPlan(kind=HLS, manifest_url="m", playlist_url="p",
                       segments=(StreamSegment("http://x/a", 0, 99),), container="mp4")
        self.assertNotEqual(a.digest, b.digest)
        self.assertNotEqual(a.digest, c.digest)


class FilenameTests(unittest.TestCase):
    def test_extension_mapping(self):
        self.assertEqual(stream_filename("http://x/show.m3u8", "ts"), "show.ts")
        self.assertEqual(stream_filename("http://x/show.mpd", "mp4"), "show.mp4")
        self.assertEqual(stream_filename("http://x/show", "ts"), "show.ts")
        self.assertEqual(stream_filename("http://x/a.b.m3u8?tok=1", "ts"), "a.b.ts")

    def test_sanitised(self):
        self.assertNotIn(":", stream_filename("http://x/we:ird.m3u8", "ts"))

    def test_universal_stripping(self):
        self.assertEqual(stream_filename("http://x/UNIversal.MPD", "mp4"), "UNIversal.mp4")


class CheckpointTests(unittest.TestCase):
    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            spool_dir, checkpoint = stream_paths(Path(td) / "f.amdl-part")
            self.assertTrue(spool_dir.name.endswith(".stream"))
            self.assertTrue(checkpoint.name.endswith(".stream.json"))
            done = {0: 100, 2: 90}
            save_checkpoint(checkpoint, "d" * 64, done)
            self.assertEqual(load_checkpoint(checkpoint, "d" * 64), done)
            self.assertEqual(load_checkpoint(checkpoint, "e" * 64), {})  # digest mismatch
            with checkpoint.open(encoding="utf-8") as handle:
                data = json.load(handle)
            self.assertEqual(data["version"], CHECKPOINT_VERSION)
            data["version"] = CHECKPOINT_VERSION + 1
            checkpoint.write_text(json.dumps(data), encoding="utf-8")
            self.assertEqual(load_checkpoint(checkpoint, "d" * 64), {})

    def test_missing_or_corrupt(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "missing.json"
            self.assertEqual(load_checkpoint(path, "d" * 64), {})
            path.write_text("{not json", encoding="utf-8")
            self.assertEqual(load_checkpoint(path, "d" * 64), {})

    def test_spool_naming_and_clear(self):
        with tempfile.TemporaryDirectory() as td:
            part = Path(td) / "f.amdl-part"
            spool_dir, checkpoint = stream_paths(part)
            spool_dir.mkdir()
            first = spool_part_path(spool_dir, 12)
            self.assertEqual(first.name, "part-000012.bin")
            first.write_bytes(b"x")
            checkpoint.write_text("{}", encoding="utf-8")
            clear_stream_state(part)
            self.assertFalse(spool_dir.exists())
            self.assertFalse(checkpoint.exists())
            clear_stream_state(part)  # idempotent


if __name__ == "__main__":
    unittest.main()
