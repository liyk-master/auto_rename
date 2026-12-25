"""Yun139 rapid_upload 请求参数回归测试。"""

from video_organizer.upload.yun139_client import Yun139


def _make_client():
    client = Yun139.__new__(Yun139)
    client.custom_part_size = 0
    captured = {}

    def fake_request(path, data, **kwargs):
        captured["path"] = path
        captured["data"] = data
        captured["kwargs"] = kwargs
        return {"success": True, "data": {"exist": True, "fileId": "f1"}}

    client._request = fake_request
    return client, captured


class TestRapidUploadPartInfos:
    def test_missing_part_infos_uses_real_part_size(self):
        client, captured = _make_client()
        size = 2 * 1024 * 1024 * 1024  # 2GB -> 首片 100MB
        client.rapid_upload(
            sha256="a" * 64,
            size=size,
            filename="movie.mkv",
            is_pc_client=True,
        )
        part = captured["data"]["partInfos"][0]
        assert part["partSize"] == client._get_part_size(size)

    def test_placeholder_1000_is_replaced(self):
        """旧 STRM URL 里的 partSize=1000 占位会被 139 判为参数不合法 04000002。"""
        client, captured = _make_client()
        size = 500 * 1024 * 1024
        client.rapid_upload(
            sha256="b" * 64,
            size=size,
            filename="movie.mkv",
            part_infos=[
                {"partNumber": 1, "partSize": 1000, "parallelHashCtx": {"partOffset": 0}}
            ],
            is_pc_client=True,
        )
        assert captured["data"]["partInfos"][0]["partSize"] == client._get_part_size(size)

    def test_small_file_part_size_equals_size(self):
        client, captured = _make_client()
        size = 12345
        client.rapid_upload(sha256="c" * 64, size=size, filename="a.mkv")
        assert captured["data"]["partInfos"][0]["partSize"] == size

    def test_valid_part_infos_kept(self):
        client, captured = _make_client()
        size = 2 * 1024 * 1024 * 1024
        valid = [
            {"partNumber": 1, "partSize": 100 * 1024 * 1024, "parallelHashCtx": {"partOffset": 0}}
        ]
        client.rapid_upload(
            sha256="d" * 64, size=size, filename="a.mkv", part_infos=valid
        )
        assert captured["data"]["partInfos"] == valid
