import os
import socket
import tempfile
import unittest
from unittest import mock

import app as stock_app
import media_conversion


def public_dns_result(host, port, type):
    return [
        (
            socket.AF_INET,
            socket.SOCK_STREAM,
            socket.IPPROTO_TCP,
            "",
            ("93.184.216.34", port),
        ),
    ]


class MediaConversionTests(unittest.TestCase):
    def setUp(self):
        stock_app.app.config.update(TESTING=True)
        stock_app.media_jobs.clear()
        self.client = stock_app.app.test_client()

    def test_index_includes_authorized_media_segment_form(self):
        response = self.client.get("/")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'id="media-start"', response.data)
        self.assertIn(b'id="media-end"', response.data)
        self.assertIn(b"YouTube", response.data)

    def test_parse_timecode_accepts_minutes_and_hours(self):
        self.assertEqual(media_conversion.parse_timecode("01:20"), 80)
        self.assertEqual(media_conversion.parse_timecode("01:02:03"), 3723)

    def test_parse_timecode_rejects_invalid_minutes_and_seconds(self):
        for value in ("1:60", "1:2:60", "1:2:3:4", "ab:cd"):
            with self.subTest(value=value), self.assertRaises(
                media_conversion.MediaProcessingError
            ):
                media_conversion.parse_timecode(value)

    def test_validate_media_url_requires_https_allowlisted_public_host(self):
        with mock.patch.object(
            media_conversion.socket,
            "getaddrinfo",
            side_effect=public_dns_result,
        ):
            result = media_conversion.validate_media_url(
                "https://media.example/audio.mp3",
                ["media.example"],
            )

        self.assertEqual(result, "https://media.example/audio.mp3")

    def test_validate_media_url_rejects_youtube_and_untrusted_hosts(self):
        for url in (
            "https://www.youtube.com/watch?v=example",
            "https://rr1---sn.googlevideo.com/audio",
        ):
            with self.subTest(url=url), self.assertRaisesRegex(
                media_conversion.MediaProcessingError,
                "不支援 YouTube",
            ):
                media_conversion.validate_media_url(
                    url,
                    ["www.youtube.com", "googlevideo.com"],
                )

        with self.assertRaisesRegex(
            media_conversion.MediaProcessingError,
            "尚未列入伺服器允許清單",
        ):
            media_conversion.validate_media_url(
                "https://other.example/audio.mp3",
                ["media.example"],
            )

    def test_validate_media_url_rejects_private_network_addresses(self):
        with (
            mock.patch.object(
                media_conversion.socket,
                "getaddrinfo",
                return_value=[
                    (
                        socket.AF_INET,
                        socket.SOCK_STREAM,
                        socket.IPPROTO_TCP,
                        "",
                        ("127.0.0.1", 443),
                    ),
                ],
            ),
            self.assertRaisesRegex(
                media_conversion.MediaProcessingError,
                "公開的網路主機",
            ),
        ):
            media_conversion.validate_media_url(
                "https://media.example/audio.mp3",
                ["media.example"],
            )

    def test_media_job_requires_rights_confirmation(self):
        response = self.client.post(
            "/api/media-jobs",
            json={
                "url": "https://media.example/audio.mp3",
                "start_time": "00:00",
                "end_time": "01:00",
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("授權", response.json["error"])

    def test_media_job_requires_allowed_host_configuration(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            response = self.client.post(
                "/api/media-jobs",
                json={
                    "url": "https://media.example/audio.mp3",
                    "start_time": "00:00",
                    "end_time": "01:00",
                    "authorized": True,
                },
            )

        self.assertEqual(response.status_code, 503)
        self.assertIn("MEDIA_ALLOWED_HOSTS", response.json["error"])

    def test_media_job_rejects_bad_time_range(self):
        with mock.patch.dict(os.environ, {"MEDIA_ALLOWED_HOSTS": "media.example"}), mock.patch.object(
            stock_app,
            "validate_media_url",
            return_value="https://media.example/audio.mp3",
        ):
            response = self.client.post(
                "/api/media-jobs",
                json={
                    "url": "https://media.example/audio.mp3",
                    "start_time": "02:00",
                    "end_time": "01:00",
                    "authorized": True,
                },
            )

        self.assertEqual(response.status_code, 400)
        self.assertIn("晚於開始", response.json["error"])

    def test_media_job_is_queued_and_download_requires_completion(self):
        with (
            mock.patch.dict(os.environ, {"MEDIA_ALLOWED_HOSTS": "media.example"}),
            mock.patch.object(
                stock_app,
                "validate_media_url",
                return_value="https://media.example/audio.mp3",
            ),
            mock.patch.object(stock_app.threading, "Thread") as thread,
        ):
            response = self.client.post(
                "/api/media-jobs",
                json={
                    "url": "https://media.example/audio.mp3",
                    "start_time": "01:20",
                    "end_time": "02:45",
                    "authorized": True,
                },
            )

        self.assertEqual(response.status_code, 202)
        job_id = response.json["job_id"]
        thread.return_value.start.assert_called_once()
        thread.assert_called_once()
        self.assertEqual(thread.call_args.kwargs["target"], stock_app.run_media_job)
        self.assertEqual(thread.call_args.kwargs["args"][2:], (["media.example"], 80, 165))

        status = self.client.get(f"/api/media-jobs/{job_id}")
        self.assertEqual(status.json["status"], "queued")
        self.assertEqual(
            self.client.get(f"/api/media-jobs/{job_id}/download").status_code,
            409,
        )

    def test_completed_media_job_serves_mp3_download(self):
        with tempfile.TemporaryDirectory() as directory:
            output_path = os.path.join(directory, "audio_segment.mp3")
            with open(output_path, "wb") as output:
                output.write(b"mp3 data")
            job_id = "a" * 32
            stock_app.media_jobs[job_id] = {
                "status": "completed",
                "stage": "completed",
                "created_at": stock_app.time.time(),
                "directory": directory,
                "output_path": output_path,
            }
            response = self.client.get(f"/api/media-jobs/{job_id}/download")
            try:
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data, b"mp3 data")
                self.assertEqual(response.mimetype, "audio/mpeg")
            finally:
                response.close()
        stock_app.media_jobs.clear()

    def test_conversion_uses_selected_segment_and_creates_mp3(self):
        with tempfile.TemporaryDirectory() as directory:
            source_path = os.path.join(directory, "source.media")
            output_path = os.path.join(directory, "segment.mp3")
            with open(source_path, "wb") as source:
                source.write(b"media")

            def run_process(command, **kwargs):
                if command[0] == "ffprobe":
                    return mock.Mock(returncode=0, stdout="120\n")
                with open(command[-1], "wb") as output:
                    output.write(b"mp3")
                return mock.Mock(returncode=0)

            with (
                mock.patch.object(
                    media_conversion,
                    "_find_executable",
                    side_effect=["ffprobe", "ffmpeg"],
                ),
                mock.patch.object(
                    media_conversion.subprocess,
                    "run",
                    side_effect=run_process,
                ) as run,
            ):
                media_conversion.convert_media_segment(source_path, output_path, 10, 15)

            self.assertTrue(os.path.isfile(output_path))
            ffmpeg_args = run.call_args.args[0]
            self.assertEqual(ffmpeg_args[ffmpeg_args.index("-ss") + 1], "10")
            self.assertEqual(ffmpeg_args[ffmpeg_args.index("-t") + 1], "5")
            self.assertEqual(ffmpeg_args[-1], output_path)

    def test_conversion_rejects_end_time_after_source_duration(self):
        with tempfile.TemporaryDirectory() as directory:
            source_path = os.path.join(directory, "source.media")
            output_path = os.path.join(directory, "segment.mp3")
            with open(source_path, "wb") as source:
                source.write(b"media")

            with (
                mock.patch.object(
                    media_conversion,
                    "_find_executable",
                    side_effect=["ffprobe", "ffmpeg"],
                ),
                mock.patch.object(
                    media_conversion.subprocess,
                    "run",
                    return_value=mock.Mock(returncode=0, stdout="10\n"),
                ) as run,
                self.assertRaisesRegex(
                    media_conversion.MediaProcessingError,
                    "超過媒體檔片長",
                ),
            ):
                media_conversion.convert_media_segment(source_path, output_path, 5, 15)

            self.assertEqual(run.call_count, 1)


if __name__ == "__main__":
    unittest.main()
