from dataclasses import dataclass

from . import adb, direct, repo
from .watchlist import Config


@dataclass
class Candidate:
    release: repo.Release
    installed_code: int | None  # None: not installed yet


def latest_releases(index: dict, cfg: Config, sdk: int, abis: list[str]) -> list[repo.Release]:
    rels = [repo.best_release(index, p, sdk, abis) for p in cfg.packages]
    rels += [direct.latest(a, abis) for a in cfg.direct]
    rels += [direct.latest_github(a) for a in cfg.github]
    return [r for r in rels if r]


def tag_tracked(cfg: Config) -> set[str]:
    """Packages whose updates come only from their GitHub release tag, not from versionCodes."""
    return {a.package for a in cfg.github if a.track_tag}


def find_updates(index: dict, cfg: Config, installed: dict[str, int], tags: dict[str, str],
                 sdk: int, abis: list[str]) -> list[Candidate]:
    """Watched apps that are missing from the phone or have a newer release than installed.

    Tag-tracked apps are outdated whenever the latest tag differs from the one we installed.
    """
    tracked = tag_tracked(cfg)
    return [Candidate(r, installed.get(r.package))
            for r in latest_releases(index, cfg, sdk, abis)
            if r.package not in installed
            or (r.version_name != tags.get(r.package) if r.package in tracked
                else r.version_code > installed[r.package])]


def _mb(n: int) -> str:
    return f"{n / 1e6:.0f}" if n >= 10e6 else f"{n / 1e6:.1f}"


def apply(serial: str, cands: list[Candidate], report=None) -> dict[str, str | None]:
    """Install each candidate; map package -> None on success or an error message.

    `report(msg, transient)` receives progress lines as they happen. A transient line (download
    progress) is superseded by the next line, so a UI can overwrite it in place.
    """
    say = report or (lambda msg, transient=False: None)
    results = {}
    for n, c in enumerate(cands, 1):
        pkg = c.release.package
        prefix = f"[{n}/{len(cands)}] {pkg}"

        def progress(done, total):
            of = f"/{_mb(total)}" if total else ""
            pct = f" ({done * 100 // total}%)" if total else ""
            say(f"{prefix}: downloading {_mb(done)}{of} MB{pct}", True)
        try:
            say(f"{prefix}: downloading…", True)
            apk = repo.download(c.release, progress)
            say(f"{prefix}: installing…", True)
            adb.install(serial, apk)
            results[pkg] = None
            say(f"ok   {pkg}", False)
        except Exception as e:  # keep going so one failure doesn't block the rest
            results[pkg] = str(e) or type(e).__name__
            say(f"FAIL {pkg}: {results[pkg]}", False)
    return results


def record(state, cands: list[Candidate], results: dict[str, str | None],
           installed: dict[str, int] | None = None) -> None:
    """Note the version of each successfully installed candidate in `state` and save it.

    `installed` is the phone's package -> versionCode after installing. Pass it when available:
    tag-tracked releases carry versionCode 0, so only the phone knows what was installed.
    """
    for c in cands:
        pkg = c.release.package
        if results[pkg] is None:
            state.installed[pkg] = (installed or {}).get(pkg, c.release.version_code)
            state.tags[pkg] = c.release.version_name
    state.save()
