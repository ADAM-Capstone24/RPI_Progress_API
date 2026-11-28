"""The Duet / Camera / Websites tabs: settings, /api/config, /api/embed-check."""

import json
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import server
from config import (CameraConfig, ConfigError, DuetConfig, HmiConfig, JobsConfig, LogConfig,
                    ServerConfig, Site, load_config)


def get_json(url):
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


@pytest.fixture(scope="module")
def sites_server():
    """A local web server whose pages send different 'may I be framed?' headers."""
    headers = {"/open": {}, "/deny": {"X-Frame-Options": "DENY"},
               "/same": {"X-Frame-Options": "SAMEORIGIN"},
               "/csp-self": {"Content-Security-Policy": "default-src 'self'; frame-ancestors 'self'"},
               "/csp-any": {"Content-Security-Policy": "frame-ancestors *"},
               "/missing": None}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            h = headers.get(self.path)
            self.send_response(404 if h is None else 200)
            for k, v in (h or {}).items():
                self.send_header(k, v)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


@pytest.mark.parametrize("path,expected", [("/open", True), ("/deny", False), ("/same", False),
                                           ("/csp-self", False), ("/csp-any", True),
                                           ("/missing", True)])  # a 404 page can still be shown
def test_embed_check(sites_server, path, expected):
    r = server.check_embeddable(sites_server + path)
    assert r["embeddable"] is expected
    if expected is False:
        assert "forbids" in r["reason"] or "only allows" in r["reason"]


def test_embed_check_unreachable():
    r = server.check_embeddable("http://127.0.0.1:9/", timeout=1)
    assert r["embeddable"] is None and "can't reach" in r["reason"]


def test_config_tabs(tmp_path):
    cfg = tmp_path / "hmi.toml"
    cfg.write_text('[duet]\nhost = "192.168.1.50"\npassword = "secret"\n'
                   '[camera]\nurl = "http://localhost:8082/stream"\n'
                   '[[sites]]\nname = "Docs"\nurl = "https://docs.example.com"\n'
                   '[[sites]]\nurl = "http://192.168.1.20/flow.html"\n')
    c = load_config(cfg)
    assert c.duet_page == "http://192.168.1.50" and c.tabs.return_after_s == 300
    assert c.camera.url.endswith("/stream") and c.camera.type == "image"
    assert [s.name for s in c.sites] == ["Docs", "http://192.168.1.20/flow.html"]

    cfg.write_text('[tabs]\nduet_url = "http://duet.local"\n')
    assert load_config(cfg).duet_page == "http://duet.local"
    cfg.write_text("")
    assert load_config(cfg).duet_page == "" and load_config(cfg).sites == []

    for bad, msg in (('[[sites]]\nname = "x"\n', "needs a url"),
                     ('[[sites]]\nurl = "ftp://x"\n', "http"),
                     ('[camera]\ntype = "video"\n', "type"),
                     ('[tabs]\nreturn_after_s = -1\n', "return_after_s")):
        cfg.write_text(bad)
        with pytest.raises(ConfigError, match=msg):
            load_config(cfg)


@pytest.fixture
def hmi(tmp_path, sites_server):
    cfg = HmiConfig(duet=DuetConfig(host=sites_server.replace("http://", ""), password="secret",
                                    poll_interval=0.05),
                    jobs=JobsConfig(folder=tmp_path), server=ServerConfig(host="127.0.0.1", port=0),
                    log=LogConfig(enabled=False),
                    camera=CameraConfig(url="http://localhost:8082/stream"),
                    sites=[Site("Open", sites_server + "/open"), Site("Blocked", sites_server + "/deny")])
    svc = server.HmiService(cfg)
    svc.url = svc.start()
    yield svc
    svc.stop()


def test_api_config_has_the_tabs_but_no_password(hmi, sites_server):
    code, c = get_json(hmi.url + "/api/config")
    assert code == 200
    assert c["duet_url"] == sites_server and c["return_after_s"] == 300
    assert c["camera"] == {"url": "http://localhost:8082/stream", "type": "image"}
    assert [s["name"] for s in c["sites"]] == ["Open", "Blocked"]
    assert "secret" not in json.dumps(c)


def test_api_embed_check(hmi):
    assert get_json(hmi.url + "/api/embed-check?site=0")[1]["embeddable"] is True
    assert get_json(hmi.url + "/api/embed-check?site=1")[1]["embeddable"] is False
    assert get_json(hmi.url + "/api/embed-check?target=duet")[0] == 200
    # Only addresses from hmi.toml: no index past the list, no free-form URLs.
    assert get_json(hmi.url + "/api/embed-check?site=2")[0] == 404
    assert get_json(hmi.url + "/api/embed-check?site=-1")[0] == 404
    assert get_json(hmi.url + "/api/embed-check?url=http://example.com")[0] == 404


def test_page_has_the_four_tabs(hmi):
    with urllib.request.urlopen(hmi.url + "/", timeout=5) as r:
        html = r.read().decode()
    for tab in ("progress", "duet", "camera", "sites"):
        assert f'data-tab="{tab}"' in html and f'id="tab-{tab}"' in html


def test_fake_duet_has_a_stand_in_page(fake):
    with urllib.request.urlopen(fake.url + "/", timeout=5) as r:
        assert r.status == 200 and b"Duet Web Control appears here" in r.read()
