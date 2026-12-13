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


def release_channel(version: str, tag: str, *, public: bool) -> str:
    """用项目版本决定发布阶段。标签非空时必须完全匹配，公开构建只接受 Beta 和正式版。"""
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


def check_release_docs(root: Path, channel: str) -> None:
    """核对导出树中的阶段标记、发行分类和最新一节变更记录，保留过往版本的原始说明。"""
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    status = {"Alpha": "3 - Alpha", "Beta": "4 - Beta", "Stable": "5 - Production/Stable"}[channel]
    classifiers = [c for c in project["classifiers"] if c.startswith("Development Status :: ")]
    if classifiers != ["Development Status :: " + status]:
        raise ValueError(f"pyproject.toml must declare {status}")
    for filename in ("README.md", "README.zh-CN.md", project["readme"]):
        text = (root / filename).read_text(encoding="utf-8")
        header = text.partition("\n## ")[0]
        if re.findall(r" · (Alpha|Beta|Stable) *$", header, re.MULTILINE) != [channel]:
            raise ValueError(f"{filename} must identify the {channel} build")
    changelog = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    latest = re.search(r"^## (.+)$", changelog, re.MULTILINE)
    expected = f"{project['version']} · {channel}"
    if not latest or latest[1] != expected:
        raise ValueError(f"CHANGELOG.md must start with {expected}")


def check_adapter_version(root: Path, version: str) -> None:
    """候选源树中的两个发行包及适配包的精确依赖必须指向同一版本。"""
    config = root / "integrations/langchain/pyproject.toml"
    adapter = tomllib.loads(config.read_text(encoding="utf-8"))["project"]
    pins = [d for d in adapter["dependencies"] if re.match(r"(?i)^dawnray[-_.]runtime\b", d.strip())]
    if (adapter["name"] != "langchain-dawnray" or adapter["version"] != version
            or pins != [f"dawnray-runtime=={version}"]):
        raise ValueError("adapter version and exact runtime dependency must match the release")


def project_links(repository: str, name: str, tag: str) -> str:
    """公开发行包指向已核对的版本标签。未打标签时使用主分支，私有构建省略项目地址。"""
    if not repository:
        return ""
    owner, _, slug = repository.partition("/")
    if slug != name or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", owner):
        raise ValueError("expected the public repository owner and project name")
    url = f"https://github.com/{repository}"
    tree = f"{url}/blob/{tag or 'main'}"
    return (
        f'\n[project.urls]\nRepository = "{url}"\nIssues = "{url}/issues"\n'
        f'Documentation = "{tree}/README.md"\nChangelog = "{tree}/CHANGELOG.md"\n'
    )


def build_packages(checkout: Path, dist: Path, *, isolated: bool, source: Path | None = None) -> None:
    """从同一提交导出的目录构建，独立校验清单可并列作为 GitHub 附件。"""
    dist.mkdir(exist_ok=True)
    if any(dist.iterdir()):
        raise ValueError(f"build output must be empty: {dist.name}")
    paths = []
    if source is not None:
        paths.append(Path(shutil.copyfile(source, dist / source.name)))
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
    """按版本核对标签，构建时只修改导出副本。"""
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
        links = project_links(args.repository, name, args.tag)
    except ValueError as error:
        parser.error(str(error))
    dist = root / "dist"
    prefix = f"{name}-{version}"
    with TemporaryDirectory() as directory:
        # 在临时目录核对同一份无历史源码，检查失败时不留下可被误用的发行文件。
        archive_path = Path(directory) / f"{prefix}-source.zip"
        subprocess.run([*git, "archive", "--format=zip", f"--prefix={prefix}/",
                        f"--output={archive_path}", tree], cwd=root, check=True)
        with zipfile.ZipFile(archive_path) as archive:
            archive.extractall(directory)
        checkout = Path(directory) / prefix
        try:
            check_release_docs(checkout, channel)
            check_adapter_version(checkout, version)
        except ValueError as error:
            parser.error(str(error))
        if args.check_only:
            print(channel)
            return
        if links:
            with (checkout / "pyproject.toml").open("a", encoding="utf-8", newline="\n") as config:
                config.write(links)
        build_packages(checkout, dist, isolated=not args.no_isolation, source=archive_path)
        if args.adapter_dir:
            build_packages(checkout / "integrations/langchain", args.adapter_dir.resolve(),
                           isolated=not args.no_isolation)


if __name__ == "__main__":
    main()
