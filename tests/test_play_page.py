"""Страница игры /play/: отдаёт сборку из media/play и не выпускает за каталог."""
from starlette.applications import Starlette
from starlette.testclient import TestClient

import play_page


class _Server:
    def __init__(self):
        self.app = Starlette()

    def custom_route(self, path, methods):
        def deco(fn):
            self.app.add_route(path, fn, methods=methods)
            return fn
        return deco


def _client():
    s = _Server()
    play_page.register_routes(s)
    return TestClient(s.app)


def test_play_redirects_to_slash():
    r = _client().get("/play", follow_redirects=False)
    assert r.status_code == 301 and r.headers["location"] == "/play/"


def test_page_loads_game_script():
    r = _client().get("/play/")
    assert r.status_code == 200
    assert 'src="dist/game.js?v=' in r.text
    assert "С НУЛЯ" in r.text


def test_game_files_served_with_types():
    c = _client()
    js = c.get("/play/dist/game.js")
    assert js.status_code == 200 and js.headers["content-type"].startswith("text/javascript")
    glb = c.get("/play/assets/humans/male.glb")
    assert glb.status_code == 200 and glb.headers["content-type"] == "model/gltf-binary"
    assert c.get("/play/assets/body/relief_male.json").status_code == 200


def test_no_escape_and_no_foreign_types():
    c = _client()
    for bad in ["/play/../config.py", "/play/..%2Fconfig.py", "/play/assets/../../play_page.py", "/play/dist/", "/play/assets/x.py"]:
        assert c.get(bad).status_code == 404, bad
    assert play_page.play_file("../config.py") is None
    assert play_page.play_file("dist/game.js") is not None
