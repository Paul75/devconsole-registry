#!/usr/bin/env python3
"""Detecte les nouvelles versions upstream et met a jour versions.json.

Usage:
  scripts/check-versions.py                  # rapport seul
  scripts/check-versions.py --write          # ecrit versions.json (+ sync embarquée DevConsole)
  scripts/check-versions.py --tool node,bun  # sous-ensemble
  scripts/check-versions.py --write --sha    # + telecharge pour calculer sha256
  scripts/check-versions.py --write --commit # + committe registry et embarquee (message genere)
  scripts/check-versions.py --write --fill-sha  # calcule les sha256 manquants des entrees existantes
  scripts/check-versions.py --add php@8.5.10 # ajoute une version (entry JSON stdin)

Outils GitHub releases: node, bun, caddy, mailpit, composer, zed, vscodium,
tabby, uniterm, oxideterm, go, postgres, windterm, bruno, cloudflared, gh, jq, keepassxc, lazygit,
mkcert, uv, drawio, gimp.
Outils APIs dediees: python (python-build-standalone + SHA256SUMS), vscode
(update.code.visualstudio.com), jdk (Adoptium API), rust (channel-rust-stable.toml),
mariadb (downloads.mariadb.org REST), mysql (tags GitHub mysql/mysql-server),
maven (apache/maven tags),
android_studio (page stable developer.android.com/studio),
android_sdk (repository2-3.xml de Google),
redis (redis/redis GitHub releases), mongodb (mongodb/mongo tags),
sqlite (page download.html de sqlite.org — commentaire CSV embarqué ;
sha256 calculés par téléchargement avec --sha, sqlite.org ne publiant que
des SHA3-256).
Outils detect-only (build local/CI requis): php, git — reportent la nouvelle
version sans deriver les URLs; lancer scripts/update-builds.sh pour construire
et publier, puis integrer la release dans versions.json.

Non couverts (pas d'API publique stable): wezterm.
sublime_merge: pas d'API non plus, mais le schema de nommage
(sublime_merge_build_NNNN) permet une detection par sondage HEAD (croissance
exponentielle + dichotomie) — les archives publiees restent disponibles.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
VERSIONS_PATH = ROOT / "versions.json"
USER_AGENT = "devconsole-registry-check-versions/1.0"


# ─── helpers ─────────────────────────────────────────────────────────────────


def github_token() -> str | None:
    if token := os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN"):
        return token
    try:
        out = subprocess.check_output(
            ["gh", "auth", "token"], text=True, stderr=subprocess.DEVNULL
        )
        return out.strip() or None
    except (OSError, subprocess.CalledProcessError):
        pass

    # Fallback: gh < 2.31 n'a pas "auth token" → lire hosts.yml
    try:
        hosts = Path(
            os.environ.get("GH_CONFIG_DIR", Path.home() / ".config" / "gh")
        ) / "hosts.yml"
        if hosts.is_file() and (
            m := re.search(
                r"(?m)^\s*oauth_token:\s*([^\s]+)\s*$",
                hosts.read_text(encoding="utf-8"),
            )
        ):
            return m.group(1)
    except OSError:
        pass
    return None


def http_get(url: str, *, binary: bool = False) -> Any:
    headers = {"User-Agent": USER_AGENT}
    if "api.github.com" in url:
        headers["Accept"] = "application/vnd.github+json"
        if token := github_token():
            headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = resp.read()
    return data if binary else data.decode("utf-8")


def http_get_json(url: str) -> Any:
    return json.loads(http_get(url))


def parse_version(v: str) -> tuple[int, ...]:
    """Parse un numero de version en tuple comparable (ignore suffixe non numerique)."""
    parts: list[int] = []
    for chunk in re.split(r"[.+_\-]", v.lstrip("v")):
        if chunk.isdigit():
            parts.append(int(chunk))
        elif m := re.match(r"^(\d+)", chunk):
            parts.append(int(m.group(1)))
        else:
            break
    return tuple(parts) if parts else (0,)


def version_gt(a: str, b: str) -> bool:
    return parse_version(a) > parse_version(b)


def max_version(versions: list[str]) -> str:
    return max(versions, key=parse_version)


def version_group(v: str) -> tuple[int, int]:
    """Extrait le tuple (major, minor) d'une version pour le groupement par ligne."""
    parts = parse_version(v)
    major = parts[0] if len(parts) > 0 else 0
    minor = parts[1] if len(parts) > 1 else 0
    return (major, minor)


def substitute_version(template: str, old: str, new: str) -> str:
    """Remplace toutes les occurrences de old par new dans une URL/chemin."""
    if old not in template:
        raise ValueError(f"version {old!r} introuvable dans le template: {template}")
    return template.replace(old, new)


GITHUB_ASSET_RE = re.compile(r"/releases/download/[^/]+/(?P<name>[^/?#]+)$")


def release_asset_name(url: str) -> str | None:
    """Nom du fichier d'une URL d'asset de release GitHub, sinon None.

    Sert a verifier qu'une URL derivee par substitution de version pointe bien
    sur un asset **publie** : un renommage cote amont (ou une substitution sur
    un schema de tag different) produit sinon une URL qui 404, ecrite sans
    bruit dans versions.json."""
    match = GITHUB_ASSET_RE.search(url or "")
    return urllib.parse.unquote(match.group("name")) if match else None


def url_exists(url: str) -> tuple[bool, str]:
    """L'URL repond-elle ? (HEAD, puis GET d'un octet si HEAD est refuse).

    Certains hebergeurs (S3, proxies) renvoient 403/405 sur HEAD : ce n'est pas
    une absence, donc on retente en GET avec `Range` avant de conclure."""
    if not url:
        return True, "vide"
    headers = {"User-Agent": USER_AGENT}
    try:
        request = urllib.request.Request(url, method="HEAD", headers=headers)
        with urllib.request.urlopen(request, timeout=60) as resp:
            return True, f"HTTP {resp.status}"
    except urllib.error.HTTPError as e:
        if e.code not in (403, 405, 501):
            return False, f"HTTP {e.code}"
    except OSError as e:
        return False, str(e)
    try:
        request = urllib.request.Request(
            url, headers={**headers, "Range": "bytes=0-0"}
        )
        with urllib.request.urlopen(request, timeout=60) as resp:
            return True, f"HTTP {resp.status}"
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}"
    except OSError as e:
        return False, str(e)


def sha256_url(url: str) -> str:
    digest = hashlib.sha256()
    headers = {"User-Agent": USER_AGENT}
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=300) as resp:
        while chunk := resp.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_from_shasums(text: str, filename: str) -> str | None:
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1].lstrip("*") == filename:
            return parts[0]
    return None


@dataclass
class Update:
    tool: str
    old_version: str | None
    new_version: str
    entry: dict[str, Any]
    mode: str  # "add" | "replace"


Checker = Callable[[dict[str, Any], argparse.Namespace], list[Update]]


# ─── checkers ────────────────────────────────────────────────────────────────


def make_entry(
    template: dict[str, Any],
    old_ver: str,
    new_ver: str,
    args: argparse.Namespace,
    tool: str = "",
) -> dict[str, Any]:
    """Derive une entry a partir du template (substitution de version) et gere
    sha256 (calcul si --sha, sinon None)."""
    entry = deepcopy(template)
    for key in ("url", "url_windows"):
        url = entry.get(key)
        # Une URL vide signifie « pas d'artefact pour cette plateforme »
        # (ex. spekter 1.4.0, sans build Windows) : ce n'est PAS un template
        # dans lequel substituer la version. La laisser passer faisait lever
        # substitute_version() et avorter le checker entier — la mise à jour
        # était perdue sans que rien ne soit écrit. Le garde strict reste
        # actif pour toute URL non vide.
        if isinstance(url, str) and url:
            entry[key] = substitute_version(url, old_ver, new_ver)
    if args.sha:
        for src, dst in (("url", "sha256"), ("url_windows", "sha256_windows")):
            if entry.get(src):
                print(f"  … {tool}: sha256 {src} …", file=sys.stderr)
                try:
                    entry[dst] = sha256_url(entry[src])
                except urllib.error.HTTPError as e:
                    print(f"  ! {tool}: echec sha {src}: {e}", file=sys.stderr)
                    entry[dst] = None
    else:
        for key in ("sha256", "sha256_windows"):
            if key in entry:
                entry[key] = None
    return entry


def check_github_latest(
    tool: str,
    repo: str,
    current: dict[str, Any],
    args: argparse.Namespace,
    *,
    tag_to_version: Callable[[str], str | None] | None = None,
) -> list[Update]:
    """Compare la release GitHub latest a la version max locale."""
    versions = current.get("versions") or {}
    if not versions:
        return []

    latest = http_get_json(f"https://api.github.com/repos/{repo}/releases/latest")
    tag = latest.get("tag_name") or ""
    if tag_to_version:
        new_ver = tag_to_version(tag)
    else:
        new_ver = tag.lstrip("v") if tag else None
    if not new_ver:
        print(f"  ! {tool}: tag ignore {tag!r}", file=sys.stderr)
        return []

    old_ver = max_version(list(versions))
    if not version_gt(new_ver, old_ver):
        return []

    template = versions[old_ver]
    entry = make_entry(template, old_ver, new_ver, args, tool)
    ensure_release_assets(tool, tag, latest, entry)

    return [Update(tool, old_ver, new_ver, entry, "add")]


def ensure_release_assets(
    tool: str, tag: str, release: dict[str, Any], entry: dict[str, Any]
) -> None:
    """Refuse une entree dont une URL ne correspond a aucun asset de la release.

    La version suivante est derivee de la precedente en substituant le numero
    de version dans le **template d'URL** ; ce template ne suit donc que les
    schemas qui ne changent pas d'une release a l'autre. Un asset renomme en
    amont, ou un tag d'un autre schema (calver, `-dev-<sha>`), produirait une
    URL plausible mais inexistante — ecrite telle quelle dans versions.json
    puis en 404 a l'installation. La liste d'assets est deja dans la reponse
    de l'API : la verification ne coute aucune requete supplementaire.

    Levee plutot qu'avertissement : le rapport doit sortir en echec, sinon un
    template perime se lirait « a jour » (cf. compteur d'echecs de `main`)."""
    names = {a.get("name") for a in (release.get("assets") or []) if a.get("name")}
    if not names:
        return
    missing = []
    for key in ("url", "url_windows"):
        url = entry.get(key)
        name = release_asset_name(url) if isinstance(url, str) else None
        if name and name not in names:
            missing.append(f"{key}={name}")
    if missing:
        raise ValueError(
            f"{tool} {tag} : asset(s) absent(s) de la release ({', '.join(missing)}) — "
            f"nom d'asset renomme en amont ou schema de version different : "
            f"mettre a jour le template dans versions.json"
        )


def check_bun(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    def tag_to_version(tag: str) -> str | None:
        # bun-v1.3.14
        m = re.match(r"^bun-v(.+)$", tag)
        return m.group(1) if m else tag.lstrip("v") or None

    return check_github_latest("bun", "oven-sh/bun", current, args, tag_to_version=tag_to_version)


def check_caddy(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    return check_github_latest("caddy", "caddyserver/caddy", current, args)


def check_mailpit(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    return check_github_latest("mailpit", "axllent/mailpit", current, args)


def check_composer(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    return check_github_latest("composer", "composer/composer", current, args)


def check_zed(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    return check_github_latest("zed", "zed-industries/zed", current, args)


def check_vscodium(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    return check_github_latest("vscodium", "VSCodium/vscodium", current, args)


def check_tabby(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    return check_github_latest("tabby", "Eugeny/tabby", current, args)


def check_electerm(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    return check_github_latest("electerm", "electerm/electerm", current, args)


def check_uniterm(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    # Releases stables ys-ll/uniterm : tag semver "v2.0.1", assets
    # uniterm-linux-amd64-v<ver>.tar.gz et
    # uniterm-windows-amd64-portable-v<ver>.zip.
    #
    # ⚠️ Le depot publie aussi une lignee **calver** ("v2026.06.17") dont le
    # nom vaut "...-alpha" alors que `prerelease` reste false : `/releases/latest`
    # peut donc renvoyer une alpha. `parse_version("2026.06.17")` est superieur
    # a "2.0.1" (comparaison numerique), et la substitution produirait
    # `uniterm-linux-amd64-v2026.06.17.tar.gz` — qui n'existe pas (les assets
    # alpha sont nommes `-dev-<sha>`). On n'accepte donc que le schema semver
    # stable, et `ensure_release_assets` verifie en plus la presence reelle de
    # l'asset.
    #
    # Les builds arm64 existent en amont (linux/windows), mais le registry ne
    # decrit qu'un artefact par OS et DevConsole est construit pour x86_64 :
    # on garde `amd64`, comme pour tous les autres outils.
    semver = re.compile(r"^v(\d+\.\d+\.\d+)$")

    def tag_to_version(tag: str) -> str | None:
        match = semver.match(tag)
        return match.group(1) if match else None

    return check_github_latest(
        "uniterm", "ys-ll/uniterm", current, args, tag_to_version=tag_to_version
    )


def check_oxideterm(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    # Releases stables AnalyseDeCircuit/oxideterm : tag "v2.5.0", assets
    # OxideTerm_<ver>_linux_x64_portable.tar.gz / ..._windows_x64_portable.zip.
    return check_github_latest("oxideterm", "AnalyseDeCircuit/oxideterm", current, args)


def check_spekter(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    # Source de vérité : les tags du repo GitLab hallyhaa/spekter
    # (pas de release officielle publiée, builds hostés sur ce registry).
    versions = current.get("versions") or {}
    if not versions:
        return []

    tags = http_get_json(
        "https://gitlab.com/api/v4/projects/hallyhaa%2Fspekter/repository/tags?per_page=30"
    )
    if not isinstance(tags, list):
        return []
    candidates = []
    for t in tags:
        name = t.get("name", "")
        ver = name[1:] if name.startswith("v") else name
        if ver and all(p.isdigit() for p in ver.split(".")):
            candidates.append(ver)
    if not candidates:
        return []
    new_ver = max(candidates, key=parse_version)
    old_ver = max_version(list(versions))
    if not version_gt(new_ver, old_ver):
        return []

    template = versions[old_ver]
    entry = make_entry(template, old_ver, new_ver, args, "spekter")
    # mode "build" : le binaire est hébergé sur ce registry (build + release à
    # faire, cf. scripts/update-builds.sh). Pas de X à pourvoir ici.
    return [Update("spekter", old_ver, new_ver, entry, "build")]


def check_go(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    versions = current.get("versions") or {}
    if not versions:
        return []

    data = http_get_json("https://go.dev/dl/?mode=json")
    stable = next((r for r in data if r.get("stable")), None)
    if not stable:
        return []

    # version: "go1.26.5"
    new_ver = stable["version"].removeprefix("go")
    old_ver = max_version(list(versions))
    if not version_gt(new_ver, old_ver):
        return []

    template = versions[old_ver]
    entry = deepcopy(template)
    files = {f["filename"]: f for f in stable.get("files", [])}

    linux = files.get(f"go{new_ver}.linux-amd64.tar.gz")
    windows = files.get(f"go{new_ver}.windows-amd64.zip")
    if linux:
        entry["url"] = f"https://go.dev/dl/{linux['filename']}"
        entry["sha256"] = linux.get("sha256")
    else:
        entry["url"] = substitute_version(template["url"], old_ver, new_ver)
        entry["sha256"] = None

    if "url_windows" in template:
        if windows:
            entry["url_windows"] = f"https://go.dev/dl/{windows['filename']}"
            entry["sha256_windows"] = windows.get("sha256")
        else:
            entry["url_windows"] = substitute_version(template["url_windows"], old_ver, new_ver)
            entry["sha256_windows"] = None

    if args.sha:
        for src, dst in (("url", "sha256"), ("url_windows", "sha256_windows")):
            if entry.get(src) and not entry.get(dst):
                print(f"  … go: sha256 {src} …", file=sys.stderr)
                entry[dst] = sha256_url(entry[src])

    return [Update("go", old_ver, new_ver, entry, "add")]


def check_needs_build(
    tool: str,
    repo: str,
    current: dict[str, Any],
    args: argparse.Namespace,
    *,
    tag_regex: str,
    prefix: str,
    buildable: Callable[[str], bool] | None = None,
    rolling: bool = False,
) -> list[Update]:
    """Detect-only pour les outils dont le binaire est produit par un build
    local/CI (php, git Linux) : signale la nouvelle version upstream sans
    deriver les URLs. Le build est declenche par scripts/update-builds.sh.

    Gere le suivi par ligne majeure (ex: PHP 8.3, 8.4, 8.5) : chaque ligne
    suivie est comparee independamment a l'upstream. `rolling=True` pour un
    outil a ligne unique (git) : la version locale la plus recente est
    comparee a la plus recente upstream, sans groupement.
    """
    versions = current.get("versions") or {}
    if not versions:
        return []

    tags = http_get_json(f"https://api.github.com/repos/{repo}/tags?per_page=100")
    stable = [m.group(1) for t in tags if (m := re.match(tag_regex, t["name"]))]
    if not stable:
        return []

    # Ligne unique : le groupement par (major, minor) ne vaudrait que pour des
    # lignes paralleles (PHP). Git incremente le mineur a chaque release
    # (2.54 → 2.55 → 2.56) : chaque nouvelle version est donc un groupe absent
    # en local, jamais compare, et la detection reste muette pour toujours.
    if rolling:
        new_ver = max_version(stable)
        old_ver = max_version(list(versions))
        if not version_gt(new_ver, old_ver):
            return []
        if buildable is not None and not buildable(new_ver):
            return []
        return [Update(tool, old_ver, new_ver, deepcopy(versions[old_ver]), "build")]

    # Index upstream par groupe (major, minor) → meilleure version du groupe
    upstream_by_group: dict[tuple[int, int], str] = {}
    for ver in stable:
        grp = version_group(ver)
        if grp not in upstream_by_group or version_gt(ver, upstream_by_group[grp]):
            upstream_by_group[grp] = ver

    # Index local par groupe → meilleure version du groupe
    current_by_group: dict[tuple[int, int], str] = {}
    for ver in versions:
        grp = version_group(ver)
        if grp not in current_by_group or version_gt(ver, current_by_group[grp]):
            current_by_group[grp] = ver

    updates: list[Update] = []
    for grp, old_ver in sorted(current_by_group.items()):
        new_ver = upstream_by_group.get(grp)
        if not new_ver or not version_gt(new_ver, old_ver):
            continue
        # Certaines builds ne sont resolubles que si l'upstream a deja indexe
        # la version (spc interroge l'endpoint JSON de php.net pour resoudre
        # la source php-src). Si une version est trop fraiche (tag git present
        # mais non indexee par l'API), on la reporte au prochain run plutot que
        # de la signaler puis echouer le build.
        if buildable is not None and not buildable(new_ver):
            continue
        template = versions[old_ver]
        entry = deepcopy(template)
        updates.append(Update(tool, old_ver, new_ver, entry, "build"))

    return updates


def check_php(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    # Tags php-src : php-8.5.9, php-8.6.0alpha3 (exclu par le regex strict),
    # php-8.5.9RC1 (exclu).
    return check_needs_build(
        "php", "php/php-src", current, args,
        tag_regex=r"^php-(\d+\.\d+\.\d+)$",
        prefix="php-",
        buildable=php_buildable,
    )


def php_buildable(ver: str) -> bool:
    """Une version PHP n'est buildable par spc que si php.net l'a deja indexee
    sur son endpoint JSON (source de resolution de spc pour php-src). Une
    version trop fraiche (tag git present mais API pas encore propagee → reponse
    {"error":"Unknown version"}) est reportee au run suivant.
    Echec reseau → False (pas de build sur une version non confirmee)."""
    try:
        data = http_get_json(
            f"https://www.php.net/releases/index.php?json&version={ver}"
        )
    except (OSError, urllib.error.HTTPError, urllib.error.URLError,
            json.JSONDecodeError):
        return False
    return data.get("version") == ver


def check_git(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    # Tags git/git : v2.55.0, v2.55.0-rc2 (exclu par le regex strict).
    # Git incremente le mineur a chaque release : une seule ligne courante,
    # donc comparaison directe de la plus recente (voir rolling=).
    return check_needs_build(
        "git", "git/git", current, args,
        tag_regex=r"^v(\d+\.\d+\.\d+)$",
        prefix="v",
        rolling=True,
    )


def check_node(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    """Met a jour chaque ligne majeure deja presente (24, 22, 20, …)."""
    versions = current.get("versions") or {}
    if not versions:
        return []

    index = http_get_json("https://nodejs.org/dist/index.json")
    majors_present = {parse_version(v)[0] for v in versions}

    best_by_major: dict[int, str] = {}
    for major in majors_present:
        candidates = [
            rel["version"].lstrip("v")
            for rel in index
            if parse_version(rel["version"].lstrip("v"))[0] == major
            and rel.get("lts") not in (False, None)
        ]
        if not candidates:
            candidates = [
                rel["version"].lstrip("v")
                for rel in index
                if parse_version(rel["version"].lstrip("v"))[0] == major
            ]
        if candidates:
            best_by_major[major] = max_version(candidates)

    current_by_major: dict[int, str] = {}
    for ver in versions:
        major = parse_version(ver)[0]
        if major not in current_by_major or version_gt(ver, current_by_major[major]):
            current_by_major[major] = ver

    updates: list[Update] = []
    for major, new_ver in sorted(best_by_major.items(), reverse=True):
        old_ver = current_by_major[major]
        if not version_gt(new_ver, old_ver):
            continue

        template = versions[old_ver]
        entry = deepcopy(template)
        entry["url"] = substitute_version(template["url"], old_ver, new_ver)
        if "url_windows" in template:
            entry["url_windows"] = substitute_version(template["url_windows"], old_ver, new_ver)

        try:
            shasums = http_get(f"https://nodejs.org/dist/v{new_ver}/SHASUMS256.txt")
            linux_name = f"node-v{new_ver}-linux-x64.tar.xz"
            win_name = f"node-v{new_ver}-win-x64.zip"
            entry["sha256"] = sha256_from_shasums(shasums, linux_name)
            if "sha256_windows" in entry:
                entry["sha256_windows"] = sha256_from_shasums(shasums, win_name)
        except urllib.error.HTTPError:
            entry["sha256"] = None
            if "sha256_windows" in entry:
                entry["sha256_windows"] = None
            if args.sha:
                for src, dst in (("url", "sha256"), ("url_windows", "sha256_windows")):
                    if entry.get(src):
                        print(f"  … node: sha256 {src} …", file=sys.stderr)
                        entry[dst] = sha256_url(entry[src])

        updates.append(Update("node", old_ver, new_ver, entry, "replace"))

    return updates


def check_vscode(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    versions = current.get("versions") or {}
    if not versions:
        return []
    releases = http_get_json("https://update.code.visualstudio.com/api/releases/stable")
    if not releases:
        return []
    new_ver = releases[0]
    old_ver = max_version(list(versions))
    if not version_gt(new_ver, old_ver):
        return []
    entry = make_entry(versions[old_ver], old_ver, new_ver, args, "vscode")
    return [Update("vscode", old_ver, new_ver, entry, "add")]


def check_postgres(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    return check_github_latest("postgres", "theseus-rs/postgresql-binaries", current, args)


def check_windterm(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    return check_github_latest("windterm", "kingToolbox/WindTerm", current, args)


def check_sublime_merge(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    """Detecte la derniere build publiée par sondage du schéma de nommage.

    Sublime Merge n'expose pas d'API publique: les archives sont nommées
    `sublime_merge_build_NNNN_x64.{tar.xz|zip}` avec un numero de build
    incrémental, et les builds publiés restent tous disponibles (pas de trou).
    On sonde donc (HEAD) les builds au-dessus de celui enregistré par
    croissance exponentielle puis dichotomie pour trouver le plus récent
    disponible sans énumérer tout l'espace.

    sha256 non publiés (pas de shasums) : calculés par téléchargement avec
    --sha, sinon None (le flux --fill-sha peut les compléter ensuite).
    """
    versions = current.get("versions") or {}
    builds = [int(v) for v in versions if v.isdigit()]
    if not builds:
        return []
    old_build = max(builds)
    old_ver = str(old_build)

    def build_available(b: int) -> bool:
        url = f"https://download.sublimetext.com/sublime_merge_build_{b}_x64.tar.xz"
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.getcode() == 200
        except urllib.error.HTTPError as e:
            return e.code != 404
        except OSError:
            return False

    if old_build >= 1_000_000:
        print("  ! sublime_merge: build enregistree invraisemblable, abandon", file=sys.stderr)
        return []

    # Prospection : double le palier jusqu'au premier build manquant. Les
    # builds etant contigus, le plus recent est dans (lo, hi].
    lo, hi, step = old_build, None, 1
    while True:
        probe = old_build + step
        if probe > 1_000_000:
            return []
        if build_available(probe):
            lo = probe
            step *= 2
        else:
            hi = probe
            break

    while hi - lo > 1:
        mid = (lo + hi) // 2
        if build_available(mid):
            lo = mid
        else:
            hi = mid

    new_ver = str(lo)
    if new_ver == old_ver:
        return []

    entry = make_entry(versions[old_ver], old_ver, new_ver, args, tool="sublime_merge")
    return [Update("sublime_merge", old_ver, new_ver, entry, "add")]


def check_bruno(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    return check_github_latest("bruno", "usebruno/bruno", current, args)


def check_cloudflared(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    return check_github_latest("cloudflared", "cloudflare/cloudflared", current, args)


def check_gh(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    return check_github_latest("gh", "cli/cli", current, args)


def check_jq(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    def tag_to_version(tag: str) -> str | None:
        m = re.match(r"^jq-(.+)$", tag)
        return m.group(1) if m else tag.lstrip("v") or None

    return check_github_latest("jq", "jqlang/jq", current, args, tag_to_version=tag_to_version)


def check_keepassxc(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    return check_github_latest("keepassxc", "keepassxreboot/keepassxc", current, args)


def check_drawio(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    # draw.io Desktop (jgraph/drawio-desktop). Tags vX.Y.Z ; URLs : tag + nom
    # d'asset portent la version sans le "v" (drawio-x86_64-<v>.AppImage /
    # draw.io-<v>-windows.zip) — la substitution générique couvre les deux
    # occurrences (v<v> du tag repris tel quel). Sha256 à calculer via
    # --sha (téléchargement) ou --fill-sha.
    return check_github_latest("drawio", "jgraph/drawio-desktop", current, args)


def check_onlyoffice(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    # ONLYOFFICE Desktop Editors (ONLYOFFICE/DesktopEditors). Tags vX.Y.Z ;
    # assets DesktopEditors-x86_64.AppImage / DesktopEditors_x64.exe.
    # La substitution générique couvre les URLs/versionnées.
    return check_github_latest("onlyoffice", "ONLYOFFICE/DesktopEditors", current, args)


def check_gimp(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    # GIMP : tags GitLab GNOME/gimp sous la forme GIMP_3_2_8. Pas de release
    # GitHub ; les binaires officiels sont sur download.gimp.org (AppImage
    # Linux x86_64 + installeur Inno Windows). La substitution générique
    # réécrit les deux URLs/sha : on force le recalcul des sha256.
    versions = current.get("versions") or {}
    if not versions:
        return []

    tags = http_get_json(
        "https://gitlab.gnome.org/api/v4/projects/GNOME%2Fgimp/repository/tags?per_page=30"
    )
    if not isinstance(tags, list):
        return []
    candidates: list[str] = []
    for t in tags:
        name = str(t.get("name", ""))
        m = re.match(r"^GIMP_(\d+)_(\d+)_(\d+)$", name)
        if m:
            candidates.append(f"{m.group(1)}.{m.group(2)}.{m.group(3)}")
    if not candidates:
        return []

    new_ver = max(candidates, key=parse_version)
    old_ver = max_version(list(versions))
    if not version_gt(new_ver, old_ver):
        return []

    template = versions[old_ver]
    entry = deepcopy(template)
    # Les URLs officielles portent la série mineure dans le chemin (v3.2/...).
    major_minor = ".".join(new_ver.split(".")[:2])
    old_major_minor = ".".join(old_ver.split(".")[:2])
    entry["url"] = template["url"].replace(
        f"/v{old_major_minor}/", f"/v{major_minor}/"
    ).replace(old_ver, new_ver)
    if isinstance(template.get("url_windows"), str):
        entry["url_windows"] = template["url_windows"].replace(
            f"/v{old_major_minor}/", f"/v{major_minor}/"
        ).replace(old_ver, new_ver)
    for src, dst in (("url", "sha256"), ("url_windows", "sha256_windows")):
        if entry.get(src):
            if args.sha:
                print(f"  … gimp: sha256 {src} …", file=sys.stderr)
                try:
                    entry[dst] = sha256_url(entry[src])
                except (urllib.error.HTTPError, urllib.error.URLError, OSError) as e:
                    print(f"  ! gimp: echec sha {src}: {e}", file=sys.stderr)
                    entry[dst] = None
            else:
                entry[dst] = None
    return [Update("gimp", old_ver, new_ver, entry, "add")]


def check_lazygit(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    return check_github_latest("lazygit", "jesseduffield/lazygit", current, args)


def check_mkcert(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    return check_github_latest("mkcert", "FiloSottile/mkcert", current, args)


def check_maven(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    def tag_to_version(tag: str) -> str | None:
        m = re.match(r"^maven-(\d+\.\d+\.\d+)$", tag)
        return m.group(1) if m else None

    return check_github_latest("maven", "apache/maven", current, args, tag_to_version=tag_to_version)


def check_uv(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    return check_github_latest("uv", "astral-sh/uv", current, args)


def check_redis(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    """Detect-only : le binaire provient du fork becomeliminal/redis (musl).

    Le fork n'a pas d'API fiable pour la detection automatique. Cette
    fonction signale les nouvelles versions upstream (redis/redis) sans
    deriver les URLs — le rebuild du fork est manuel. Redis ne suit qu'une
    ligne a la fois : une seule ligne courante, donc comparaison directe de
    la plus recente (voir rolling=), sinon un passage 7.4 -> 8.0 passerait
    inapercu (chaque version mineure est un nouveau groupe).
    """
    return check_needs_build(
        "redis", "redis/redis", current, args,
        tag_regex=r"^(\d+\.\d+\.\d+)$",
        prefix="",
        rolling=True,
    )


def check_sqlite(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    """Detecte les nouvelles versions via la page de téléchargement sqlite.org.

    sqlite.org n'expose pas d'API stable : on parse le commentaire CSV embarqué
    dans download.html (PRODUCT,VERSION,RELATIVE-URL,SIZE,SHA3-HASH). Les URLs
    changent d'année (`/2026/`) et le nom de fichier encode la version
    (3.X.Y → 3XXYY00) : on dérive donc les URLs complètes directement du
    RELATIVE-URL plutôt que par substitution.

    Binaire Linux en mode "build" : les outils officiels sqlite.org
    (sqlite-tools-linux-x64) sont liés dynamiquement contre une glibc récente
    (≥ 2.38) et ne démarrent pas sur les systèmes plus anciens (ex. Ubuntu
    22.04 / glibc 2.35). On produit donc un binaire musl **statique**
    (scripts/build-sqlite.sh) publié en release `sqlite-<ver>`, à l'instar de
    git/redis. Le binaire Windows sqlite.org reste utilisé tel quel
    (auto-suffisant, pas de glibc).

    sqlite.org ne publie que des SHA3-256 (incompatibles avec le sha256 du
    registre) : les sha256 sont calculés par téléchargement uniquement avec
    --sha, sinon laissés vides (l'entrée fonctionne sans, comme mongodb).
    """
    versions = current.get("versions") or {}
    if not versions:
        return []

    html = http_get("https://www.sqlite.org/download.html")
    # Ligne CSV : PRODUCT,VERSION,RELATIVE-URL,SIZE-IN-BYTES,SHA3-HASH
    rel = {}
    for line in html.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) >= 3 and parts[2].startswith("20") and "/sqlite-tools-" in parts[2]:
            name = parts[2].split("/")[-1]
            if name.startswith("sqlite-tools-linux-x64-"):
                rel["linux"] = parts[2]
            elif name.startswith("sqlite-tools-win-x64-"):
                rel["win"] = parts[2]

    if "linux" not in rel:
        print("  ! sqlite: liens sqlite-tools-linux-x64 introuvables dans download.html", file=sys.stderr)
        return []

    m = re.search(r"sqlite-tools-linux-x64-(\d{6,8})\.zip", rel["linux"])
    if not m:
        print("  ! sqlite: version in parseable dans l'URL", file=sys.stderr)
        return []
    # Encodage 3XXYYZZ → X.Y.Z
    code = m.group(1)
    new_ver = f"{code[0]}.{int(code[1:3])}.{int(code[3:5])}"

    old_ver = max_version(list(versions))
    if not version_gt(new_ver, old_ver):
        return []

    template = versions[old_ver]
    entry = deepcopy(template)
    # URL linux laissée en placeholder : le mode "build" la remplace par
    # l'artefact statique publié (release sqlite-<ver>) via update-builds.sh.
    entry["url"] = f"https://www.sqlite.org/{rel['linux']}"

    if "url_windows" in entry:
        if "win" in rel:
            entry["url_windows"] = f"https://www.sqlite.org/{rel['win']}"
        else:
            print("  ! sqlite: pas de lien win-x64 ; sha256_windows non calculable", file=sys.stderr)
            entry["url_windows"] = None

    return [Update("sqlite", old_ver, new_ver, entry, "build")]


def check_mongodb(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    """Detecte les nouvelles versions via les tags de mongodb/mongo.

    Les tags suivent le format ``r<version>`` (ex: ``r8.3.8``). Les pre-releases
    (alpha, rc) sont exclues. Les URLs sont derivees du pattern CDN
    ``fastdl.mongodb.org``. Les sha256 ne sont pas fournis par MongoDB :
    utiliser ``--sha`` pour les calculer.
    """
    versions = current.get("versions") or {}
    if not versions:
        return []

    tags = http_get_json("https://api.github.com/repos/mongodb/mongo/tags?per_page=100")
    stable = []
    for t in tags:
        m = re.match(r"^r(\d+\.\d+\.\d+)$", t["name"])
        if m:
            stable.append(m.group(1))
    if not stable:
        return []

    current_by_major: dict[int, str] = {}
    for ver in versions:
        major = parse_version(ver)[0]
        if major not in current_by_major or version_gt(ver, current_by_major[major]):
            current_by_major[major] = ver

    best_by_major: dict[int, str] = {}
    for ver in stable:
        major = parse_version(ver)[0]
        if major not in best_by_major or version_gt(ver, best_by_major[major]):
            best_by_major[major] = ver

    updates: list[Update] = []
    for major, new_ver in sorted(best_by_major.items()):
        old_ver = current_by_major.get(major)
        if not old_ver or not version_gt(new_ver, old_ver):
            continue

        entry = deepcopy(versions[old_ver])
        entry["url"] = (
            f"https://fastdl.mongodb.org/linux/"
            f"mongodb-linux-x86_64-ubuntu2204-{new_ver}.tgz"
        )
        if "url_windows" in entry:
            entry["url_windows"] = (
                f"https://fastdl.mongodb.org/windows/"
                f"mongodb-windows-x86_64-{new_ver}.zip"
            )

        for src, dst in (("url", "sha256"), ("url_windows", "sha256_windows")):
            if entry.get(src):
                if args.sha:
                    print(f"  … mongodb: sha256 {src} …", file=sys.stderr)
                    try:
                        entry[dst] = sha256_url(entry[src])
                    except urllib.error.HTTPError as e:
                        print(f"  ! mongodb: echec sha {src}: {e}", file=sys.stderr)
                        entry[dst] = None
                else:
                    entry[dst] = None

        updates.append(Update("mongodb", old_ver, new_ver, entry, "add"))

    return updates


def check_rust(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    versions = current.get("versions") or {}
    if not versions:
        return []

    text = http_get("https://static.rust-lang.org/dist/channel-rust-stable.toml")
    m = re.search(r'\[pkg\.rust\]\s*version = "([^"]+)"', text)
    if not m:
        return []
    # "1.97.1 (8bab26f4f 2026-07-14)" → "1.97.1"
    new_ver = m.group(1).split()[0]
    old_ver = max_version(list(versions))
    if not version_gt(new_ver, old_ver):
        return []

    entry = deepcopy(versions[old_ver])
    for key, triple, dst in (
        ("url", "x86_64-unknown-linux-gnu", "sha256"),
        ("url_windows", "x86_64-pc-windows-msvc", "sha256_windows"),
    ):
        if key not in entry or not isinstance(entry[key], str):
            continue
        entry[key] = substitute_version(entry[key], old_ver, new_ver)
        hm = re.search(
            r"\[pkg\.rust\.target\." + re.escape(triple) + r"\]\s*(?:[^\[]*?)xz_hash = \"([0-9a-f]+)\"",
            text,
        )
        if hm:
            entry[dst] = hm.group(1)
        elif args.sha:
            entry[dst] = sha256_url(entry[key])
        else:
            entry[dst] = None

    return [Update("rust", old_ver, new_ver, entry, "add")]


def check_jdk(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    versions = current.get("versions") or {}
    if not versions:
        return []

    current_by_feature: dict[int, str] = {}
    for ver in versions:
        feature = parse_version(ver)[0]
        if feature not in current_by_feature or version_gt(ver, current_by_feature[feature]):
            current_by_feature[feature] = ver

    updates: list[Update] = []
    for feature in sorted(current_by_feature):
        try:
            linux = http_get_json(
                f"https://api.adoptium.net/v3/assets/latest/{feature}/hotspot"
                "?architecture=x64&image_type=jdk&os=linux&project=jdk"
            )
            windows = http_get_json(
                f"https://api.adoptium.net/v3/assets/latest/{feature}/hotspot"
                "?architecture=x64&image_type=jdk&os=windows&project=jdk"
            )
        except urllib.error.HTTPError:
            continue
        if not linux or not windows:
            continue

        m = re.match(r"^jdk-(\d+\.\d+\.\d+)\+(\d+)$", linux[0]["release_name"])
        if not m:
            continue
        new_ver = m.group(1)
        old_ver = current_by_feature[feature]
        if not version_gt(new_ver, old_ver):
            continue

        entry = deepcopy(versions[old_ver])
        linux_pkg = linux[0]["binary"]["package"]
        entry["url"] = linux_pkg["link"]
        entry["sha256"] = linux_pkg.get("checksum")
        if "url_windows" in entry:
            windows_pkg = windows[0]["binary"]["package"]
            entry["url_windows"] = windows_pkg["link"]
            entry["sha256_windows"] = windows_pkg.get("checksum")
        updates.append(Update("jdk", old_ver, new_ver, entry, "replace"))

    return updates


def check_python(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    versions = current.get("versions") or {}
    if not versions:
        return []

    release = http_get_json(
        "https://api.github.com/repos/astral-sh/python-build-standalone/releases/latest"
    )
    tag = release.get("tag_name") or ""
    assets = {a["name"] for a in release.get("assets", [])}
    if not tag or not assets:
        return []

    asset_re = re.compile(
        r"^cpython-(\d+\.\d+\.\d+)\+\d{8}-([a-zA-Z0-9_.-]+)-install_only\.tar\.gz$"
    )
    platform_re = re.compile(r"cpython-[\d.]+\+\d{8}-(.+)-install_only\.tar\.gz")

    majors = {version_group(v) for v in versions}
    current_by_major: dict[tuple[int, int], str] = {}
    for ver in versions:
        major = version_group(ver)
        if major not in current_by_major or version_gt(ver, current_by_major[major]):
            current_by_major[major] = ver

    best_by_major: dict[tuple[int, int], str] = {}
    for name in assets:
        m = asset_re.match(name)
        if not m:
            continue
        major = version_group(m.group(1))
        if major not in majors:
            continue
        if major not in best_by_major or version_gt(m.group(1), best_by_major[major]):
            best_by_major[major] = m.group(1)

    if not best_by_major:
        return []

    try:
        shasums = http_get(
            f"https://github.com/astral-sh/python-build-standalone/releases/download/{tag}/SHA256SUMS"
        )
    except urllib.error.HTTPError:
        shasums = None

    updates: list[Update] = []
    for major, new_ver in sorted(best_by_major.items()):
        old_ver = current_by_major[major]
        if not version_gt(new_ver, old_ver):
            continue

        entry = deepcopy(versions[old_ver])
        for key in ("url", "url_windows"):
            if key not in entry or not isinstance(entry[key], str):
                continue
            pm = platform_re.search(entry[key])
            platform = pm.group(1) if pm else None
            asset_name = (
                f"cpython-{new_ver}+{tag}-{platform}-install_only.tar.gz" if platform else None
            )
            if asset_name and asset_name not in assets:
                fallback = (
                    "x86_64-unknown-linux-gnu"
                    if platform and platform.endswith("unknown-linux-gnu")
                    else "x86_64-pc-windows-msvc"
                )
                asset_name = f"cpython-{new_ver}+{tag}-{fallback}-install_only.tar.gz"
            if not asset_name or asset_name not in assets:
                continue
            entry[key] = (
                f"https://github.com/astral-sh/python-build-standalone/releases/download/{tag}/{asset_name}"
            )
            dst = "sha256" if key == "url" else "sha256_windows"
            if shasums:
                entry[dst] = sha256_from_shasums(shasums, asset_name)
            elif args.sha:
                entry[dst] = sha256_url(entry[key])
            else:
                entry[dst] = None

        updates.append(Update("python", old_ver, new_ver, entry, "add"))

    return updates


def check_mariadb(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    versions = current.get("versions") or {}
    if not versions:
        return []

    current_by_major: dict[str, str] = {}
    for ver in versions:
        parts = parse_version(ver)
        major = f"{parts[0]}.{parts[1]}" if len(parts) >= 2 else ver
        if major not in current_by_major or version_gt(ver, current_by_major[major]):
            current_by_major[major] = ver

    updates: list[Update] = []
    for major, old_ver in current_by_major.items():
        try:
            data = http_get_json(f"https://downloads.mariadb.org/rest-api/mariadb/{major}/")
        except urllib.error.HTTPError:
            continue
        releases = data.get("releases") or {}
        candidates = [v for v in releases if re.match(r"^\d+\.\d+\.\d+$", v)]
        if not candidates:
            continue
        new_ver = max_version(candidates)
        if not version_gt(new_ver, old_ver):
            continue

        entry = deepcopy(versions[old_ver])
        entry["url"] = substitute_version(entry["url"], old_ver, new_ver)
        if "url_windows" in entry:
            entry["url_windows"] = substitute_version(entry["url_windows"], old_ver, new_ver)

        linux_sha = next(
            (
                f.get("checksum", {}).get("sha256sum")
                for f in releases[new_ver].get("files", [])
                if f.get("file_name") == f"mariadb-{new_ver}-linux-systemd-x86_64.tar.gz"
            ),
            None,
        )
        entry["sha256"] = linux_sha
        if not linux_sha and args.sha:
            entry["sha256"] = sha256_url(entry["url"])

        if "sha256_windows" in entry:
            entry["sha256_windows"] = sha256_url(entry["url_windows"]) if args.sha else None

        updates.append(Update("mariadb", old_ver, new_ver, entry, "add"))

    return updates


def check_mysql(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    """Detecte les nouveaux patchs MySQL via les tags GitHub mysql/mysql-server.

    Oracle n'expose pas d'API publique stable pour lister les versions MySQL
    (le CDN cdn.mysql.com et dev.mysql.com tombent regulierement). Les tags du
    depot officiel mysql/mysql-server suivent la nomenclature `mysql-X.Y.Z`
    pour chaque release (p.ex. mysql-8.4.11), doublonnes par `mysql-cluster-*`
    qui sont ignores ici. Les tags ne portent pas de checksum : le sha256 est
    calcule par telechargement avec --sha, sinon laisse a null.
    """
    versions = current.get("versions") or {}
    if not versions:
        return []

    current_by_major: dict[str, str] = {}
    for ver in versions:
        parts = parse_version(ver)
        major = f"{parts[0]}.{parts[1]}" if len(parts) >= 2 else ver
        if major not in current_by_major or version_gt(ver, current_by_major[major]):
            current_by_major[major] = ver

    # Paginer les tags GitHub jusqu'a couvrir toutes les series presentes.
    latest_by_major: dict[str, str] = {}
    page = 1
    while page <= 10:
        try:
            tags = http_get_json(
                f"https://api.github.com/repos/mysql/mysql-server/tags?per_page=100&page={page}"
            )
        except urllib.error.HTTPError:
            break
        if not tags:
            break
        for tag in tags:
            name = tag.get("name") or ""
            m = re.fullmatch(r"mysql-(\d+)\.(\d+)\.(\d+)", name)
            if not m:
                continue  # mysql-cluster-*, prereleases, etc.
            major = f"{int(m.group(1))}.{int(m.group(2))}"
            ver = f"{int(m.group(1))}.{int(m.group(2))}.{int(m.group(3))}"
            cur = latest_by_major.get(major)
            if cur is None or version_gt(ver, cur):
                latest_by_major[major] = ver
        if len(tags) < 100:
            break
        page += 1

    updates: list[Update] = []
    for major, old_ver in current_by_major.items():
        new_ver = latest_by_major.get(major)
        if not new_ver or not version_gt(new_ver, old_ver):
            continue
        entry = make_entry(versions[old_ver], old_ver, new_ver, args, tool="mysql")
        updates.append(Update("mysql", old_ver, new_ver, entry, "add"))

    # Nouvelle serie : propose la serie X.Y la plus recente absente du registry,
    # uniquement si elle depasse la version max globale (evite de reproposer des
    # series EOL/anciennes manquantes comme 5.x ou 9.6 apres adoption de 26.7).
    overall_max = max_version(list(versions))
    new_series = {
        m: v
        for m, v in latest_by_major.items()
        if m not in current_by_major and version_gt(v, overall_max)
    }
    if new_series:
        new_major, new_ver = max(new_series.items(), key=lambda kv: parse_version(kv[1]))

        def _new_series_url(tmpl: str, major: str, ver: str) -> str:
            url = re.sub(r"MySQL-\d+\.\d+", f"MySQL-{major}", tmpl)
            return re.sub(r"mysql-\d+\.\d+\.\d+", f"mysql-{ver}", url)

        template_ver = max_version(list(versions))
        entry = deepcopy(versions[template_ver])
        entry["url"] = _new_series_url(entry.get("url", ""), new_major, new_ver)
        if entry.get("url_windows"):
            entry["url_windows"] = _new_series_url(entry["url_windows"], new_major, new_ver)
        if args.sha:
            for src, dst in (("url", "sha256"), ("url_windows", "sha256_windows")):
                url = entry.get(src)
                if not url:
                    continue
                print(f"  … mysql: sha256 {src} …", file=sys.stderr)
                try:
                    entry[dst] = sha256_url(url)
                except urllib.error.HTTPError as e:
                    print(f"  ! mysql: echec sha {src}: {e}", file=sys.stderr)
                    entry[dst] = None
        else:
            for key in ("sha256", "sha256_windows"):
                if key in entry:
                    entry[key] = None

        def _url_ok(url: str) -> bool:
            req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": USER_AGENT})
            try:
                with urllib.request.urlopen(req, timeout=20) as resp:
                    return resp.status == 200
            except Exception:
                return False

        if not _url_ok(entry["url"]):
            print(f"  ! mysql: serie {new_major} ignoree, {entry['url']} introuvable", file=sys.stderr)
        elif entry.get("url_windows") and not _url_ok(entry["url_windows"]):
            print(
                f"  ! mysql: serie {new_major} ignoree, {entry['url_windows']} introuvable",
                file=sys.stderr,
            )
        else:
            updates.insert(0, Update("mysql", None, new_ver, entry, "add"))

    return updates


def check_android_studio(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    """Detecte la version stable d'Android Studio.

    La page https://developer.android.com/studio est rendue cote serveur avec
    les liens ide-zips du build stable courant:
      https://edgedl.me.gvt1.com/android/studio/ide-zips/{version}/android-studio-{codename}-linux.tar.gz
    """
    versions = current.get("versions") or {}
    if not versions:
        return []

    html = http_get("https://developer.android.com/studio")
    links = re.findall(
        r"(https://[a-z0-9.-]*gvt1\.com/android/studio/ide-zips/"
        r"(\d+(?:\.\d+)+)/android-studio-[a-z0-9]+-linux\.tar\.gz)",
        html,
    )
    if not links:
        return []

    url = max(links, key=lambda m: parse_version(m[1]))[0]
    m_ver = re.search(r"ide-zips/(\d+(?:\.\d+)+)/", url)
    if not m_ver:
        return []
    new_ver = m_ver.group(1)

    old_ver = max_version(list(versions))
    if not version_gt(new_ver, old_ver):
        return []

    entry = deepcopy(versions[old_ver])
    entry["url"] = url
    if isinstance(entry.get("url_windows"), str):
        entry["url_windows"] = url.replace("-linux.tar.gz", "-windows.zip")

    for src, dst in (("url", "sha256"), ("url_windows", "sha256_windows")):
        if entry.get(src):
            if args.sha:
                print(f"  … android_studio: sha256 {src} …", file=sys.stderr)
                try:
                    entry[dst] = sha256_url(entry[src])
                except urllib.error.HTTPError as e:
                    print(f"  ! android_studio: echec sha {src}: {e}", file=sys.stderr)
                    entry[dst] = None
            else:
                entry[dst] = None

    return [Update("android_studio", old_ver, new_ver, entry, "add")]


def check_android_sdk(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    """Detecte le dernier API level Android et les cmdline-tools.

    Le registre versionne android_sdk par API level (35, 36, ...). La source est
    le repository XML de Google (repository2-3.xml): platforms;android-NN pour
    l'API level, et le paquet cmdline-tools;latest pour l'archive sdkmanager.
    """
    versions = current.get("versions") or {}
    if not versions:
        return []

    xml = http_get("https://dl.google.com/android/repository/repository2-3.xml")
    apis = [int(a) for a in re.findall(r'path="platforms;android-(\d+)"', xml)]
    if not apis:
        return []

    new_ver = str(max(apis))
    old_ver = max_version(list(versions))
    if not version_gt(new_ver, old_ver):
        return []

    seg = re.search(
        r'<remotePackage path="cmdline-tools;latest">.*?</remotePackage>', xml, re.S
    )
    linux_tools = win_tools = None
    if seg:
        ml = re.search(
            r"<url>commandlinetools-linux-(\d+)_latest\.zip</url>", seg.group(0)
        )
        mw = re.search(
            r"<url>commandlinetools-win-(\d+)_latest\.zip</url>", seg.group(0)
        )
        linux_tools = ml.group(1) if ml else None
        win_tools = mw.group(1) if mw else None
    if not linux_tools:
        return []

    entry = deepcopy(versions[old_ver])
    entry["url"] = (
        f"https://dl.google.com/android/repository/"
        f"commandlinetools-linux-{linux_tools}_latest.zip"
    )
    if isinstance(entry.get("url_windows"), str) and win_tools:
        entry["url_windows"] = (
            f"https://dl.google.com/android/repository/"
            f"commandlinetools-win-{win_tools}_latest.zip"
        )

    for src, dst in (("url", "sha256"), ("url_windows", "sha256_windows")):
        if entry.get(src):
            if args.sha:
                print(f"  … android_sdk: sha256 {src} …", file=sys.stderr)
                try:
                    entry[dst] = sha256_url(entry[src])
                except urllib.error.HTTPError as e:
                    print(f"  ! android_sdk: echec sha {src}: {e}", file=sys.stderr)
                    entry[dst] = None
            else:
                entry[dst] = None

    return [Update("android_sdk", old_ver, new_ver, entry, "add")]


CHECKERS: dict[str, Checker] = {
    "node": check_node,
    "bun": check_bun,
    "caddy": check_caddy,
    "mailpit": check_mailpit,
    "composer": check_composer,
    "zed": check_zed,
    "vscodium": check_vscodium,
    "tabby": check_tabby,
    "electerm": check_electerm,
    "uniterm": check_uniterm,
    "oxideterm": check_oxideterm,
    "spekter": check_spekter,
    "go": check_go,
    "php": check_php,
    "git": check_git,
    "python": check_python,
    "vscode": check_vscode,
    "jdk": check_jdk,
    "rust": check_rust,
    "postgres": check_postgres,
    "mariadb": check_mariadb,
    "mysql": check_mysql,
    "windterm": check_windterm,
    "sublime_merge": check_sublime_merge,
    "bruno": check_bruno,
    "cloudflared": check_cloudflared,
    "gh": check_gh,
    "jq": check_jq,
    "keepassxc": check_keepassxc,
    "drawio": check_drawio,
    "onlyoffice": check_onlyoffice,
    "gimp": check_gimp,
    "lazygit": check_lazygit,
    "mkcert": check_mkcert,
    "maven": check_maven,
    "uv": check_uv,
    "redis": check_redis,
    "mongodb": check_mongodb,
    "sqlite": check_sqlite,
    "android_studio": check_android_studio,
    "android_sdk": check_android_sdk,
}

# ─── apply / main ────────────────────────────────────────────────────────────


def fill_missing_shas(data: dict[str, Any], tools: list[str]) -> list[str]:
    """Calcule les sha256 manquants (None/"") des entrees existantes.

    Passe independante des checkers : telecharge chaque URL pour calculer le
    hash des entrees deja presentes dans versions.json dont le sha256 (ou
    sha256_windows) est vide. Retourne la liste des hashes remplis, sous la
    forme « <outil> <version> » (vide si rien a faire) — le libelle sert au
    message de commit de --commit, le nombre s'en deduit.
    """
    filled: list[str] = []
    for name, tool in (data.get("tools") or {}).items():
        if tools and name not in tools:
            continue
        for ver, entry in (tool.get("versions") or {}).items():
            if not isinstance(entry, dict):
                continue
            for src, dst in (("url", "sha256"), ("url_windows", "sha256_windows")):
                url = entry.get(src)
                if not isinstance(url, str) or not url:
                    continue
                if entry.get(dst):
                    continue
                print(f"  … {name} {ver}: sha256 {src} …", file=sys.stderr)
                try:
                    entry[dst] = sha256_url(url)
                    filled.append(f"{name} {ver}")
                except urllib.error.HTTPError as e:
                    print(f"  ! {name} {ver}: echec sha {src}: {e}", file=sys.stderr)
    return filled


def apply_updates(data: dict[str, Any], updates: list[Update]) -> dict[str, Any]:
    out = deepcopy(data)
    tools = out.setdefault("tools", {})

    for upd in updates:
        tool = tools.setdefault(upd.tool, {"versions": {}})
        versions: dict[str, Any] = tool.setdefault("versions", {})

        if upd.mode == "replace" and upd.old_version and upd.old_version in versions:
            # Remplace la cle (nouvelle version) en conservant l'ordre relatif
            new_versions: dict[str, Any] = {}
            for ver, meta in versions.items():
                if ver == upd.old_version:
                    new_versions[upd.new_version] = upd.entry
                else:
                    new_versions[ver] = meta
            tool["versions"] = new_versions
        else:
            # Inserer en tete
            tool["versions"] = {upd.new_version: upd.entry, **versions}

    return sort_versions_data(out)


def sort_versions_data(data: dict[str, Any]) -> dict[str, Any]:
    """Trie les versions de chaque outil par ordre semantique decroissant
    (newest first), coherent avec list_versions() cote Rust, pour que
    versions.json reste lisible et stable a chaque ecriture."""
    out = deepcopy(data)
    for tool in (out.get("tools") or {}).values():
        versions = tool.get("versions")
        if not isinstance(versions, dict) or not versions:
            continue
        tool["versions"] = {
            v: versions[v]
            for v in sorted(versions, key=parse_version, reverse=True)
        }
    return out


# ─── detection du tools_dir DevConsole ───────────────────────────────────────

def find_portable_root() -> Path | None:
    """Replique la logique Rust (utils/paths.rs) : un repertoire contenant un
    fichier `.portable` marque la racine d'une cle USB pour DevConsole."""
    start = Path(__file__).resolve()
    for d in (start, *start.parents):
        if (d / ".portable").is_file():
            return d
    return None


def read_settings_tools_dir() -> Path | None:
    """Lit un toolsDir personnalise dans les settings DevConsole (si present)."""
    candidates = [
        Path.home() / ".config" / "devconsole" / "config" / "devconsole.settings.json",
        Path.home() / ".local" / "share" / "devconsole" / "config" / "devconsole.settings.json",
        Path.home() / ".config" / "devconsole" / "devconsole.settings.json",
    ]
    for p in candidates:
        try:
            if p.is_file():
                cfg = json.loads(p.read_text(encoding="utf-8"))
                v = (cfg.get("toolsDir") or "").strip()
                if v:
                    return Path(v)
        except (OSError, json.JSONDecodeError):
            continue
    return None


def default_tools_dir() -> Path | None:
    """Resout le tools_dir DevConsole utilise par le script (autorise l'override
    DEVCONSOLE_TOOLS_DIR puis l'auto-detection, a defaut None)."""
    if env := os.environ.get("DEVCONSOLE_TOOLS_DIR"):
        return Path(env)
    root = find_portable_root()
    if root is not None:
        return root / "data" / "tools"
    if custom := read_settings_tools_dir():
        return custom
    std = Path.home() / ".local" / "share" / "devconsole" / "tools"
    if std.exists():
        return std
    return None


def list_installed_versions(tools_dir: Path, tool: str) -> list[str]:
    """Verifie sur disque les versions installees de l'outil (sous-dossiers de
    `<tools>/<tool>`, hors dossiers speciaux `active`/`tmp` et caches `.*`)."""
    d = tools_dir / tool
    if not d.is_dir():
        return []
    versions: list[str] = []
    for e in d.iterdir():
        if not e.is_dir():
            continue
        name = e.name
        if name.startswith(".") or name in ("active", "tmp"):
            continue
        if parse_version(name) == (0,):
            # Dossier non-versionne (ex: gopath, npm-global, ...) : ignore,
            # on ne classifie que ce qui ressemble a une version.
            continue
        versions.append(name)
    versions.sort(key=parse_version, reverse=True)
    return versions


def active_version_on_disk(tools_dir: Path, tool: str) -> str | None:
    """Version active sur le disque : symlink `active` sinon la plus recente
    installee (replique VersionManager::get_active_version)."""
    d = tools_dir / tool
    link = d / "active"
    if link.is_symlink():
        try:
            target = link.resolve()
            return target.name
        except OSError:
            pass
    versions = list_installed_versions(tools_dir, tool)
    return versions[0] if versions else None


def warn_orphaned_replace(updates: list[Update], tools_dir: Path | None) -> None:
    """Pour chaque `replace` d'une version encore installee/active sur disque,
    avertit que cette version sort du registre : elle devient invisible/
    non-reinstallable alors que DevConsole la pointe encore. La version de
    remplacement n'existe pas forcement sur le disque."""
    if tools_dir is None:
        return
    for u in updates:
        if u.mode != "replace" or not u.old_version:
            continue
        installed = list_installed_versions(tools_dir, u.tool)
        if not installed:
            continue
        exact = [v for v in installed if v == u.old_version]
        if not exact:
            continue
        active = active_version_on_disk(tools_dir, u.tool)
        role = "ACTIVE" if active == u.old_version else "installee"
        new_installed = u.new_version in installed
        print(
            f"\n  ⚠️  {u.tool} {u.old_version} {role} sur le disque "
            f"({', '.join(installed)})",
            file=sys.stderr,
        )
        print(
            f"     → elle est RETIREE du registre (remplacee par {u.new_version}) et "
            f"devient invisible/inconnue dans DevConsole.",
            file=sys.stderr,
        )
        if not new_installed:
            print(
                f"     → reellement la version {u.new_version} n'est PAS encore "
                f"installee sur le disque.",
                file=sys.stderr,
            )
        print(
            f"     → action recommandee : dans DevConsole (Paramètres > versions), "
            f"installe puis active la version {u.new_version} pour ne pas rester "
            f"sur une version orpheline.",
            file=sys.stderr,
        )
        print(file=sys.stderr)


def write_versions_json(data: dict[str, Any]) -> None:
    """Ecrit versions.json puis le formate (npm run format / prettier).

    json.dumps(indent=2) ne produit pas la sortie exacte de prettier :
    sans ce passage, chaque ecriture laisse un JSON non conforme, et
    comme le hook pre-commit ne couvre pas les JSON, la salete part au
    commit. Formater ICI — apres l'ecriture, avant la copie vers
    l'embarquee — fait que les deux fichiers sont propres en un seul
    passage."""
    VERSIONS_PATH.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    try:
        proc = subprocess.run(
            ["npm", "run", "format"],
            cwd=str(ROOT),
            # stdout/consomme par --json : prettier listerait ses fichiers
            # au milieu de la sortie machine.
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
    except OSError as e:
        print(
            f"  ⚠ Formatage prettier impossible ({e}) — lancer npm run format "
            "dans devconsole-registry avant le commit",
            file=sys.stderr,
        )
        return
    if proc.returncode != 0:
        print(
            f"  ⚠ npm run format en echec (rc={proc.returncode}) — "
            f"versions.json peut rester non forme",
            file=sys.stderr,
        )
        if proc.stderr.strip():
            print(proc.stderr.strip(), file=sys.stderr)


def devconsole_repo() -> Path | None:
    """Repo DevConsole (embarquee), meme resolution que
    scripts/sync-embedded-registry.sh : $DEVCONSOLE_REPO, sinon le parent du
    registry. Les deux candidats doivent etre un depot git."""
    env = os.environ.get("DEVCONSOLE_REPO", "").strip()
    if env:
        candidate = Path(env)
    elif (ROOT.parent / ".git").is_dir():
        candidate = ROOT.parent
    else:
        return None
    return candidate if (candidate / ".git").is_dir() else None


def commit_subject(prefix: str, tools: list[str]) -> str:
    """Sujet de commit, convention du registre : « update go »,
    « update zed et drawio », « update a, b et c ». Dedoublonne en gardant
    l'ordre d'apparition (celui du rapport, celui que l'utilisateur vient de
    lire)."""
    names = list(dict.fromkeys(tools))
    if not names:
        return prefix
    if len(names) == 1:
        return f"{prefix} {names[0]}"
    return f"{prefix} " + ", ".join(names[:-1]) + f" et {names[-1]}"


def commit_paths(repo: Path, paths: list[str], message: str) -> bool:
    """Commit exactement ces chemins (retourne False s'il n'y a rien a faire).

    `git commit <chemins>` prend le contenu du DISQUE de ces seuls fichiers :
    les modifications deja indexees du depot ne partent pas avec le commit,
    contrairement a un `git add <chemin>` + `git commit` qui embarquerait
    tout l'index (et le travail en cours de l'utilisateur avec)."""
    if not (repo / ".git").is_dir():
        print(f"  ⚠ {repo} n'est pas un depot git — commit laisse a la main", file=sys.stderr)
        return False
    try:
        state = subprocess.run(
            ["git", "-C", str(repo), "status", "--porcelain", "--", *paths],
            capture_output=True,
            text=True,
            check=True,
        )
        if not state.stdout.strip():
            return False
        subprocess.run(
            ["git", "-C", str(repo), "commit", "--only", "-m", message, "--", *paths],
            check=True,
        )
    except (OSError, subprocess.CalledProcessError) as e:
        print(f"  ⚠ commit echoue dans {repo} ({e}) — committer a la main", file=sys.stderr)
        return False
    print(f"✓ Commit cree dans {repo} : {message.splitlines()[0]}", file=sys.stderr)
    return True


def update_details(updates: list[Update]) -> list[str]:
    """Corps du message de commit, une ligne par mise a jour."""
    details = []
    for u in updates:
        if u.mode == "add" or not u.old_version:
            details.append(f"{u.tool} {u.new_version} (ajout)")
        else:
            details.append(f"{u.tool} {u.old_version} → {u.new_version}")
    return details


def auto_commit(
    tools: list[str],
    details: list[str],
    *,
    embedded: bool,
    prefix: str = "update",
) -> None:
    """Commit registry + embarquee avec un message genere (--commit).

    `embedded=False` pour les chemins qui n'ont pas synchronise l'embarquee
    (--add, --fill-sha) : la copie n'a pas ete refaite, donc le fichier du
    repo DevConsole n'a pas a partir avec ce message (il peut porter des
    modifications locales sans rapport)."""
    subject = commit_subject(prefix, tools)
    message = subject
    if details:
        message += "\n\n" + "\n".join(f"- {d}" for d in details)
    commit_paths(ROOT, ["versions.json"], message)
    if not embedded:
        return
    dc_repo = devconsole_repo()
    if dc_repo is None:
        print(
            "  ⚠ repo DevConsole introuvable — embarque non commitee "
            "(DEVCONSOLE_REPO a definir)",
            file=sys.stderr,
        )
        return
    commit_paths(dc_repo, [str(Path("src-tauri") / "resources" / "versions.json")], message)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--write",
        action="store_true",
        help="Ecrit les mises a jour dans versions.json",
    )
    parser.add_argument(
        "--sha",
        action="store_true",
        help="Telecharge les archives pour calculer sha256 (lent)",
    )
    parser.add_argument(
        "--fill-sha",
        action="store_true",
        help="Calcule les sha256 manquants (null/vides) des entrees existantes, "
        "sans verifier les nouveautes. Combiner avec --write pour appliquer.",
    )
    parser.add_argument(
        "--tool",
        help="Outils a traiter (csv). Defaut: tous les checkers, ou tous les "
        "outils du registre avec --fill-sha",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Sortie machine (liste d'updates)",
    )
    parser.add_argument(
        "--add",
        metavar="tool@version",
        help="Ajoute une version dans versions.json (entry JSON sur stdin). "
        "Usage par scripts/update-builds.sh apres publication de la release.",
    )
    parser.add_argument(
        "--commit",
        action="store_true",
        help="Committe registry et embarquee apres ecriture, avec un message "
        "genere (« update zed et drawio »). Necessite --write ou --add.",
    )
    parser.add_argument(
        "--tools-dir",
        metavar="PATH",
        help="Chemin du tools_dir DevConsole (la ou les versions sont "
        "installees). Detecte automatiquement (portable/XDG/settings) si omis. "
        "Sert a alerter quand un 'replace' retire une version encore installee.",
    )
    args = parser.parse_args()

    if args.commit and not (args.write or args.add):
        print("--commit necessite --write (ou --add).", file=sys.stderr)
        return 2

    if args.add:
        tool, _, version = args.add.partition("@")
        if not tool or not version:
            print("Usage: --add tool@version  (entry JSON sur stdin)", file=sys.stderr)
            return 2
        entry = json.load(sys.stdin)
        data = json.loads(VERSIONS_PATH.read_text(encoding="utf-8"))
        data = apply_updates(data, [Update(tool, None, version, entry, "add")])
        write_versions_json(data)
        print(f"Ajoute {tool} {version} dans {VERSIONS_PATH}", file=sys.stderr)
        if args.commit:
            # Pas de sync ici (c'est update-builds.sh qui le fait apres tous
            # les --add) : seule la registry est commitee.
            auto_commit([tool], [f"{tool} {version} (ajout)"], embedded=False)
        return 0

    tools = [t.strip() for t in args.tool.split(",") if t.strip()] if args.tool else []
    data = json.loads(VERSIONS_PATH.read_text(encoding="utf-8"))

    if args.fill_sha:
        # Sans --tool, couvre tous les outils du registre (pas seulement les
        # checkers : le fill s'applique aussi a mysql, wezterm, ...).
        fill_tools = tools or list(data.get("tools") or {})
        unknown = [t for t in fill_tools if t not in (data.get("tools") or {})]
        if unknown:
            print(f"Outils inconnus: {', '.join(unknown)}", file=sys.stderr)
            print(f"Disponibles: {', '.join(data.get('tools') or {})}", file=sys.stderr)
            return 2
        filled = fill_missing_shas(data, fill_tools)
        if args.write:
            if filled:
                data = sort_versions_data(data)
                write_versions_json(data)
                print(
                    f"Ecrit {VERSIONS_PATH} ({len(filled)} sha256 rempli(s))",
                    file=sys.stderr,
                )
                if args.commit:
                    # Pas de sync sur ce chemin : seule la registry est commitee.
                    auto_commit(
                        [label.split()[0] for label in filled],
                        list(dict.fromkeys(filled)),
                        embedded=False,
                        prefix="sha256",
                    )
            else:
                print("Aucun sha256 manquant.", file=sys.stderr)
        else:
            print(
                f"{len(filled)} sha256 a remplir. Relancer avec --write pour appliquer.",
                file=sys.stderr,
            )
        return 0

    if not tools:
        tools = list(CHECKERS)
    unknown = [t for t in tools if t not in CHECKERS]
    if unknown:
        print(f"Outils inconnus: {', '.join(unknown)}", file=sys.stderr)
        print(f"Disponibles: {', '.join(CHECKERS)}", file=sys.stderr)
        return 2

    all_updates: list[Update] = []

    for name in tools:
        current = (data.get("tools") or {}).get(name) or {}
        print(f"→ {name}", file=sys.stderr)
        try:
            found = CHECKERS[name](current, args)
        except Exception as e:
            print(f"  ! erreur: {e}", file=sys.stderr)
            continue
        if not found:
            cur = list((current.get("versions") or {}))
            label = max_version(cur) if cur else "?"
            print(f"  = a jour ({label})", file=sys.stderr)
        for upd in found:
            print(f"  ↑ {upd.old_version} → {upd.new_version} [{upd.mode}]", file=sys.stderr)
        all_updates.extend(found)

    if args.json:
        print(
            json.dumps(
                [
                    {
                        "tool": u.tool,
                        "old": u.old_version,
                        "new": u.new_version,
                        "mode": u.mode,
                    }
                    for u in all_updates
                ],
                indent=2,
            )
        )

    if not all_updates:
        print("Aucune mise a jour.", file=sys.stderr)
        return 0

    if args.tools_dir:
        tools_dir = Path(args.tools_dir)
    else:
        tools_dir = default_tools_dir()
    if tools_dir is None:
        print(
            "\n  (tools_dir DevConsole non detecte : ignore le controle de "
            "versions orphelines, passe --tools-dir pour l'activer)",
            file=sys.stderr,
        )
    warn_orphaned_replace(all_updates, tools_dir)

    build_updates = [u for u in all_updates if u.mode == "build"]
    write_updates = [u for u in all_updates if u.mode != "build"]
    if build_updates:
        tools_build = ", ".join(sorted({u.tool for u in build_updates}))
        print(
            f"{len(build_updates)} outil(s) a construire ({tools_build}) : "
            "lancer scripts/update-builds.sh",
            file=sys.stderr,
        )

    if args.write:
        if write_updates:
            new_data = apply_updates(data, write_updates)
            write_versions_json(new_data)
            print(
                f"Ecrit {VERSIONS_PATH} ({len(write_updates)} update(s))",
                file=sys.stderr,
            )
            # Sync automatique de l'embarquée DevConsole (src-tauri/resources/
            # versions.json) — même comportement que update-builds.sh.
            sync_script = ROOT / "scripts" / "sync-embedded-registry.sh"
            synced = False
            if sync_script.is_file():
                env = dict(os.environ)
                if args.commit:
                    # --commit committe lui-même : le rappel « Committez… » du
                    # sync deviendrait un doublon contredit une ligne plus bas.
                    env["SYNC_COMMIT_HINT"] = "0"
                try:
                    subprocess.run(
                        [str(sync_script)],
                        check=True,
                        cwd=str(ROOT),
                        env=env,
                    )
                    synced = True
                except subprocess.CalledProcessError as e:
                    print(
                        f"  ⚠ Sync embarquée échouée (rc={e.returncode}) — "
                        f"relancer manuellement : scripts/sync-embedded-registry.sh",
                        file=sys.stderr,
                    )
            if args.commit:
                auto_commit(
                    [u.tool for u in write_updates],
                    update_details(write_updates),
                    embedded=synced,
                )
    else:
        print(
            f"{len(write_updates)} update(s) ecrivable(s). Relancer avec --write "
            "pour appliquer.",
            file=sys.stderr,
        )

    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\nInterrompu.", file=sys.stderr)
        raise SystemExit(130)
