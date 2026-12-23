"""从已提交的文件树构建无历史源码、sdist、通用 wheel 和 SHA-256 清单。"""

import argparse
import hashlib
import re
import shutil
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory

_ADAPTER = Path("integrations/langchain")


def release_channel(version: str, tag: str, *, public: bool) -> str:
    """根据项目版本判断发布阶段。若提供标签，标签必须与版本完全匹配。公开构建仅接受 Beta 版和正式版。"""
    if tag and tag != "v" + version:
        raise ValueError("tag must match the version in pyproject.toml")
    number = r"(?:0|[1-9][0-9]*)"
    match = re.fullmatch(rf"{number}\.{number}\.{number}(?:([ab]){number})?", version)
    if not match:
        raise ValueError("expected X.Y.ZaN, X.Y.ZbN or X.Y.Z in pyproject.toml")
    channel = {"a": "Alpha", "b": "Beta", None: "Stable"}[match.group(1)]
    if public and channel == "Alpha":
        raise ValueError("public builds require a Beta or stable version")
    return channel


def check_release_metadata(root: Path, channel: str) -> None:
    """两个包共用一个版本和一份发行说明。分类、精确依赖和变更记录首节都要与该版本一致。"""
    status = {"Alpha": "3 - Alpha", "Beta": "4 - Beta", "Stable": "5 - Production/Stable"}[channel]

    def read_project(directory: Path) -> dict:
        config = directory / "pyproject.toml"
        project = tomllib.loads(config.read_text(encoding="utf-8"))["project"]
        classifiers = [c for c in project.get("classifiers", []) if c.startswith("Development Status :: ")]
        if classifiers != ["Development Status :: " + status]:
            raise ValueError(f"{config.relative_to(root)} must declare {status}")
        return project

    version = read_project(root)["version"]
    adapter = read_project(root / _ADAPTER)
    pins = [d for d in adapter["dependencies"] if re.match(r"(?i)^dawnray[-_.]+runtime(?![\w.-])", d.strip())]
    if (adapter["name"] != "langchain-dawnray" or adapter["version"] != version
            or pins != [f"dawnray-runtime=={version}"]):
        raise ValueError("adapter version and exact runtime dependency must match the release")

    changelog = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    latest = re.search(r"^## (.+)$", changelog, re.MULTILINE)
    expected = f"{version} · {channel}"
    if not latest or latest[1] != expected:
        raise ValueError(f"CHANGELOG.md must start with {expected}")


def project_links(repository: str, name: str, version: str, directory: Path = Path()) -> str:
    """公开包在创建标签前构建。按版本生成文档链接，发布时就无需重新打包。私有构建省略项目地址。"""
    if not repository:
        return ""
    owner, _, slug = repository.partition("/")
    if slug != name or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", owner):
        raise ValueError("expected the public repository owner and project name")
    url = f"https://github.com/{repository}"
    tree = f"{url}/blob/v{version}"
    guide = (directory / "README.md").as_posix()
    return (
        f'\n[project.urls]\nRepository = "{url}"\nIssues = "{url}/issues"\n'
        f'Documentation = "{tree}/{guide}"\nChangelog = "{tree}/CHANGELOG.md"\n'
    )


def build_packages(checkout: Path, dist: Path, *, isolated: bool, links: str, source: Path | None = None) -> None:
    """从同一提交导出的源码构建两个包。各自的校验清单名称不同，可以放在同一发布页。"""
    dist.mkdir(exist_ok=True)
    if any(dist.iterdir()):
        raise ValueError(f"build output must be empty: {dist.name}")
    paths = []
    if source is not None:
        paths.append(Path(shutil.copyfile(source, dist / source.name)))
    # 核心包的源码发行包也包含适配器源码。只在构建各自的包时追加链接，保留嵌套项目的原始配置。
    if links:
        with (checkout / "pyproject.toml").open("a", encoding="utf-8", newline="\n") as config:
            config.write(links)
    command = [sys.executable, "-I", "-m", "build", "--outdir", str(dist)]
    if not isolated:
        command.append("--no-isolation")
    subprocess.run(command, cwd=checkout, check=True)
    wheel, = dist.glob("*-py3-none-any.whl")
    sdist, = dist.glob("*.tar.gz")
    lines = [f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n" for path in (*paths, sdist, wheel)]
    manifest = "SHA256SUMS.txt" if source is not None else "LANGCHAIN-SHA256SUMS.txt"
    (dist / manifest).write_text("".join(lines), encoding="ascii", newline="\n")
    print("".join(lines), end="")


def main() -> None:
    """根据项目版本核对标签。构建时只改动导出的副本，保留原始工作目录。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", default="", help="Confirmed public OWNER/REPOSITORY")
    parser.add_argument("--tag", default="", help="Require this tag to match the package version")
    parser.add_argument("--no-isolation", action="store_true", help="Use preinstalled build tools")
    parser.add_argument("--adapter-dir", type=Path, help="Also build the adapter in this empty directory")
    parser.add_argument("--check-only", action="store_true", help="Check HEAD and print the release channel without building")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    git = ["git", "-c", "core.fsmonitor=false", "-c", "core.autocrlf=false"]
    tree = subprocess.check_output([*git, "rev-parse", "HEAD^{tree}"], cwd=root).decode().strip()
    project = tomllib.loads(subprocess.check_output([*git, "show", f"{tree}:pyproject.toml"], cwd=root).decode())["project"]
    name, version = project["name"], project["version"]
    try:
        channel = release_channel(version, args.tag, public=bool(args.repository))
        links = project_links(args.repository, name, version)
    except ValueError as error:
        parser.error(str(error))
    dist = root / "dist"
    prefix = f"{name}-{version}"
    with TemporaryDirectory() as directory:
        # 只核对版本时，导出检查所需的元数据即可。
        paths = ["pyproject.toml", "CHANGELOG.md", (_ADAPTER / "pyproject.toml").as_posix()] if args.check_only else []
        archive_path = Path(directory) / f"{prefix}-source.zip"
        subprocess.run([*git, "archive", "--format=zip", f"--prefix={prefix}/",
                        f"--output={archive_path}", tree, "--", *paths], cwd=root, check=True)
        with zipfile.ZipFile(archive_path) as archive:
            archive.extractall(directory)
        checkout = Path(directory) / prefix
        try:
            check_release_metadata(checkout, channel)
        except ValueError as error:
            parser.error(str(error))
        if args.check_only:
            print(channel)
            return
        build_packages(checkout, dist, isolated=not args.no_isolation, links=links, source=archive_path)
        if args.adapter_dir:
            build_packages(checkout / _ADAPTER, args.adapter_dir.resolve(),
                           isolated=not args.no_isolation, links=project_links(args.repository, name, version, _ADAPTER))


if __name__ == "__main__":
    main()
