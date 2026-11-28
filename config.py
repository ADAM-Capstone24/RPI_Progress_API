"""Read hmi.toml, the HMI's settings file. Standard library only (Python 3.11+)."""

import tomllib
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_CONFIG = Path(__file__).with_name("hmi.toml")


class ConfigError(Exception):
    pass


@dataclass
class DuetConfig:
    host: str = ""             # empty = not set yet
    password: str = ""
    poll_interval: float = 0.25
    timeout: float = 2.0


@dataclass
class JobsConfig:
    folder: Path = Path("~/gcodes").expanduser()   # where <part>_job.json files are
    window: int = 128          # points the tools may lag behind the file position
    off_path_mm: float = 1.0   # warn when the tools are this far from the planned path


@dataclass
class ServerConfig:
    host: str = "0.0.0.0"
    port: int = 8080


@dataclass
class LogConfig:
    enabled: bool = True
    folder: Path = Path(__file__).with_name("logs")


@dataclass
class ControlsConfig:
    enabled: bool = False      # machine commands (pause/resume) from the screen


@dataclass
class TabsConfig:
    duet_url: str = ""          # Duet Web Control; empty = http://<[duet] host>
    return_after_s: int = 300   # Camera/Websites go back to Progress after this long untouched (0 = never)


@dataclass
class CameraConfig:
    url: str = ""               # empty = no camera yet
    type: str = "image"         # "image": an MJPEG stream or snapshot; "page": a camera's web page


@dataclass
class Site:
    name: str
    url: str


@dataclass
class HmiConfig:
    duet: DuetConfig = field(default_factory=DuetConfig)
    jobs: JobsConfig = field(default_factory=JobsConfig)
    server: ServerConfig = field(default_factory=ServerConfig)
    log: LogConfig = field(default_factory=LogConfig)
    controls: ControlsConfig = field(default_factory=ControlsConfig)
    tabs: TabsConfig = field(default_factory=TabsConfig)
    camera: CameraConfig = field(default_factory=CameraConfig)
    sites: list = field(default_factory=list)   # list of Site

    @property
    def duet_page(self) -> str:
        """Address of Duet Web Control for the Duet tab ("" if no Duet address yet)."""
        if self.tabs.duet_url:
            return self.tabs.duet_url
        h = self.duet.host.strip().rstrip("/")
        return "" if not h else h if "://" in h else f"http://{h}"


def load_config(path=DEFAULT_CONFIG) -> HmiConfig:
    path = Path(path)
    if not path.is_file():
        raise ConfigError(f"settings file not found: {path}")
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path.name}: {e}") from None

    d = data.get("duet", {})
    duet = DuetConfig(host=str(d.get("host", "")).strip(), password=str(d.get("password", "")),
                      poll_interval=float(d.get("poll_interval", 0.25)),
                      timeout=float(d.get("timeout", 2.0)))
    if duet.poll_interval < 0.05:
        raise ConfigError(f"{path.name}: [duet] poll_interval must be at least 0.05 s")
    if duet.timeout <= 0:
        raise ConfigError(f"{path.name}: [duet] timeout must be > 0")

    def folder_of(value):
        p = Path(str(value)).expanduser()
        return p if p.is_absolute() else path.parent / p   # relative to the settings file

    j = data.get("jobs", {})
    jobs = JobsConfig(folder=folder_of(j.get("folder", "~/gcodes")), window=int(j.get("window", 128)),
                      off_path_mm=float(j.get("off_path_mm", 1.0)))
    if jobs.window < 1:
        raise ConfigError(f"{path.name}: [jobs] window must be at least 1")
    if jobs.off_path_mm <= 0:
        raise ConfigError(f"{path.name}: [jobs] off_path_mm must be > 0")

    s = data.get("server", {})
    server = ServerConfig(host=str(s.get("host", "0.0.0.0")), port=int(s.get("port", 8080)))
    if not 0 <= server.port <= 65535:
        raise ConfigError(f"{path.name}: [server] port must be 0-65535")

    lg = data.get("log", {})
    log = LogConfig(enabled=bool(lg.get("enabled", True)), folder=folder_of(lg.get("folder", "logs")))

    controls = ControlsConfig(enabled=bool(data.get("controls", {}).get("enabled", False)))

    t = data.get("tabs", {})
    tabs = TabsConfig(duet_url=str(t.get("duet_url", "")).strip(),
                      return_after_s=int(t.get("return_after_s", 300)))
    if tabs.return_after_s < 0:
        raise ConfigError(f"{path.name}: [tabs] return_after_s must be 0 (never) or more")

    c = data.get("camera", {})
    camera = CameraConfig(url=str(c.get("url", "")).strip(), type=str(c.get("type", "image")).strip())
    if camera.type not in ("image", "page"):
        raise ConfigError(f'{path.name}: [camera] type must be "image" or "page"')

    sites = []
    for k, s in enumerate(data.get("sites", [])):
        if not isinstance(s, dict) or not str(s.get("url", "")).strip():
            raise ConfigError(f"{path.name}: [[sites]] entry {k + 1} needs a url")
        url = str(s["url"]).strip()
        if not url.startswith(("http://", "https://")):
            raise ConfigError(f"{path.name}: [[sites]] url must start with http:// or https:// ({url})")
        sites.append(Site(name=str(s.get("name", url)).strip() or url, url=url))

    return HmiConfig(duet=duet, jobs=jobs, server=server, log=log, controls=controls,
                     tabs=tabs, camera=camera, sites=sites)
