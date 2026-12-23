"""版本号相同并不保证内容相同。用源码、测试和安装文件核对待发布的包是否来自同一次构建。"""

import hashlib
import runpy
import tomllib
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
_BUILD = runpy.run_path(str(_SCRIPTS / "build_release.py"))
_VERIFY = runpy.run_path(str(_SCRIPTS / "verify_release.py"))


class ReleasePolicyTests(unittest.TestCase):
    """在临时文件中演练从内部验收到公开版本的切换。"""

    def test_guides_run_python_examples_in_order_and_skip_prose(self) -> None:
        """安装说明可以只有命令。出现 Python 示例时，同一文档按顺序自测。"""
        guide = _VERIFY["guide"]
        with TemporaryDirectory() as directory, redirect_stdout(StringIO()):
            path = Path(directory) / "README.md"
            path.write_text("# Install\n\n```sh\npython -m pip install .\n```\n", encoding="utf-8")
            self.assertFalse(guide(path))
            path.write_text("```python  \nvalue = 41\n```\n\nExample\n\n```python\nresult = value + 1\n```\n",
                            encoding="utf-8")
            namespace = {}
            exec(guide(path), namespace)
            self.assertEqual(namespace["result"], 42)
            path.write_text("```python\nassert False\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "README.md"):
                guide(path)

    def test_adapter_must_match_the_release_and_pin_the_runtime(self) -> None:
        check = _BUILD["check_release_metadata"]
        with TemporaryDirectory() as directory:
            root = Path(directory)
            release = 'classifiers = ["Development Status :: 5 - Production/Stable"]\n'
            (root / "pyproject.toml").write_text('[project]\nversion = "1.0.0"\n' + release, encoding="utf-8")
            (root / "CHANGELOG.md").write_text("## 1.0.0 · Stable\n", encoding="utf-8")
            manifest = root / "integrations/langchain/pyproject.toml"
            manifest.parent.mkdir(parents=True)
            adapter = ('[project]\nname = "langchain-dawnray"\nversion = "1.0.0"\n'
                       'dependencies = ["dawnray-runtime==1.0.0"]\n' + release)
            manifest.write_text(adapter, encoding="utf-8")
            check(root, "Stable")
            for stale in (
                adapter.replace('version = "1.0.0"', 'version = "0.1.0b3"'),
                adapter.replace("==1.0.0", "==0.1.0b3"),
                adapter.replace("==1.0.0", ">=1.0.0"),
                adapter.replace("5 - Production/Stable", "4 - Beta"),
                adapter.replace(release, ""),
            ):
                with self.subTest(adapter=stale), self.assertRaises(ValueError):
                    manifest.write_text(stale, encoding="utf-8")
                    check(root, "Stable")

    def test_adapter_metadata_checks_built_version_and_runtime_pin(self) -> None:
        check = _VERIFY["check_metadata"]
        files = {
            "pyproject.toml": (b'[project]\nname="langchain-dawnray"\nversion="1.2.3"\n'
                               b'description="Adapter"\nrequires-python=">=3.12"\n'
                               b'license="MIT"\nreadme="README.md"\ndependencies=["dawnray-runtime==1.2.3"]'),
            "README.md": b"Guide",
        }
        raw = (b"Metadata-Version: 2.4\nName: langchain-dawnray\nVersion: 1.2.3\nSummary: Adapter\n"
               b"Requires-Python: >=3.12\nLicense-Expression: MIT\nDescription-Content-Type: text/markdown\n"
               b"Requires-Dist: dawnray-runtime==1.2.3\n\nGuide")
        for kind in ("wheel", "sdist"):
            self.assertEqual(check(raw, files, kind, adapter_version="1.2.3"), {})
            # 即使源码和包内元数据彼此一致，也要检查是否多了一条允许安装其他运行时版本的依赖。
            extra = files["pyproject.toml"].replace(b'1.2.3"]', b'1.2.3","Dawnray_Runtime>=1"]')
            duplicate = raw.replace(b"\n\nGuide", b"\nRequires-Dist: Dawnray_Runtime>=1\n\nGuide")
            with self.assertRaisesRegex(ValueError, "adapter version"):
                check(duplicate, {**files, "pyproject.toml": extra}, kind, adapter_version="1.2.3")
            for broken in (raw.replace(b"==1.2.3", b">=1.2.3"), raw.replace(b"Version: 1.2.3", b"Version: 1.2.4")):
                with self.assertRaises(ValueError):
                    check(broken, files, kind, adapter_version="1.2.3")

    def test_release_channels_and_tags(self) -> None:
        channel = _BUILD["release_channel"]
        self.assertEqual(channel("0.1.0a6", "", public=False), "Alpha")
        for version, expected in (("0.1.0b1", "Beta"), ("1.12.3", "Stable")):
            for public in (False, True):
                self.assertEqual(channel(version, "", public=public), expected)
                self.assertEqual(channel(version, "v" + version, public=public), expected)
        for version in ("0.1.0a6", "0.1.0rc1", "0.1.0.dev1", "0.1.0+dev", "0.1.0.post1",
                        "1.0", "01.0.0", "0.1.0b", "0.1.0b01", "0.1.0b1\n"):
            with self.subTest(version=version), self.assertRaises(ValueError):
                channel(version, "v" + version, public=True)
        for tag in ("0.1.0b1", "v0.1.0", "v0.1.0b2"):
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                channel("0.1.0b1", tag, public=True)

    def test_public_links_are_pinned_before_the_tag_exists(self) -> None:
        """主分支构建的公开包直接引用版本标签，发布时不再改写元数据。"""
        links = _BUILD["project_links"]
        name = "dawnray-runtime"
        self.assertEqual(links("", name, "0.1.0a6"), "")
        with self.assertRaises(ValueError):
            links("example/dawnray-runtime-dev", name, "0.1.0b1")
        for version in ("0.1.0b1", "1.0.0"):
            urls = tomllib.loads(links("example/" + name, name, version))["project"]["urls"]
            base = f"https://github.com/example/{name}/blob/v{version}"
            self.assertEqual(urls["Documentation"], base + "/README.md")
            self.assertEqual(urls["Changelog"], base + "/CHANGELOG.md")
            adapter = tomllib.loads(links("example/" + name, name, version, Path("integrations/langchain")))
            self.assertEqual(adapter["project"]["urls"]["Documentation"],
                             base + "/integrations/langchain/README.md")

    def test_release_classifier_and_first_changelog_entry_match_the_version(self) -> None:
        """GitHub 取首节作为发布说明，历史小节的版本和阶段可以不同。"""
        check = _BUILD["check_release_metadata"]
        with TemporaryDirectory() as directory:
            root = Path(directory)
            files = {
                "CHANGELOG.md": "# Changelog\n\n## 0.1.0b1 · Beta\n\nNew features\n\n## 0.1.0a6 · Alpha\n",
                "pyproject.toml": ('[project]\nversion = "0.1.0b1"\n'
                                   'classifiers = ["Development Status :: 4 - Beta"]\n'),
            }
            adapter = root / "integrations/langchain/pyproject.toml"
            adapter.parent.mkdir(parents=True)
            adapter.write_text(files["pyproject.toml"] + 'name = "langchain-dawnray"\n'
                               'dependencies = ["dawnray-runtime==0.1.0b1"]\n', encoding="utf-8")
            for name, text in files.items():
                (root / name).write_text(text, encoding="utf-8")
            check(root, "Beta")
            for name, source, replacement in (
                ("CHANGELOG.md", "0.1.0b1", "0.1.0b2"),
                ("CHANGELOG.md", "Beta", "Stable"),
                ("pyproject.toml", "4 - Beta", "3 - Alpha"),
            ):
                with self.subTest(name=name, replacement=replacement):
                    stale = files[name].replace(source, replacement)
                    (root / name).write_text(stale, encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, name):
                        check(root, "Beta")
                    (root / name).write_text(files[name], encoding="utf-8")


class ReleaseTests(unittest.TestCase):
    """用独立的小型文件树检查产物来源，不执行二次构建或网络操作。"""

    def setUp(self) -> None:
        """文件树模拟 Windows 检出，ZIP 保持原始换行。"""
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "source"
        self.files = {
            "tests/test_sample.py": b"assert True\n",
            "examples/01_sample.py": b"print(1)\n",
            "src/sample/__init__.py": b"VALUE = 1\n",
            "src/sample/py.typed": b"",
            "pyproject.toml": (b'[project]\nname = "sample"\nversion = "1"\ndescription = "Sample"\n'
                               b'readme = "ABOUT.md"\nlicense = "MIT"\nrequires-python = ">=3.12"\n'),
            "LICENSE": b"MIT\n",
            "ABOUT.md": "# 示例\n\n保留正文中的空行和换行。\n".encode(),
            "README.md": b"# Sample\n",
        }
        self.archive = Path(tmp.name) / "sample.zip"
        with ZipFile(self.archive, "w") as z:
            for name, data in self.files.items():
                z.writestr("sample-1/" + name, data)
                target = self.root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data.replace(b"\n", b"\r\n"))

    def metadata(self, headers: bytes = b"") -> bytes:
        """在同一份标准元数据中按需加入公开仓库链接。"""
        return (b"Metadata-Version: 2.4\nName: sample\nVersion: 1\nSummary: Sample\n"
                b"License-Expression: MIT\nRequires-Python: >=3.12\nDescription-Content-Type: text/markdown\n"
                + headers + b"\n" + self.files["ABOUT.md"])

    def write_candidate(self, metadata: bytes) -> Path:
        """生成与内容相符的校验清单，确保失败来自包元数据比对。"""
        dist = self.root / "dist"
        dist.mkdir(exist_ok=True)
        source = dist / "sample-1-source.zip"
        source.write_bytes(self.archive.read_bytes())
        sdist = dist / "sample-1.tar.gz"
        # check_files 在解包前只需要源码发行包的摘要，解包后的内容由 check_sdist 单独验证。
        sdist.write_bytes(b"sample")
        wheel = dist / "sample-1-py3-none-any.whl"
        with ZipFile(wheel, "w") as archive:
            for name, content in self.files.items():
                if name.startswith("src/"):
                    archive.writestr(name.removeprefix("src/"), content)
            archive.writestr("sample-1.dist-info/licenses/LICENSE", self.files["LICENSE"])
            archive.writestr("sample-1.dist-info/METADATA", metadata)
        lines = [f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.name}\n" for p in (source, sdist, wheel)]
        (dist / "SHA256SUMS.txt").write_text("".join(lines), encoding="ascii")
        return dist

    def test_manifests_cover_the_entire_upload_directory(self) -> None:
        """即使清单中的文件都正确，目录里多余的文件也可能被一并上传，因此要检查整个目录。"""
        dist = self.write_candidate(self.metadata())
        check = _VERIFY["check_files"]
        for name in ("other-1-py3-none-any.whl", "other-1.tar.gz", "notes.md"):
            extra = dist / name
            extra.write_bytes(b"unexpected")
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "unexpected"):
                check(dist, "sample", "1")
            extra.unlink()
        wheel = next(dist.glob("*.whl"))
        wheel.write_bytes(wheel.read_bytes() + b"changed")
        with self.assertRaisesRegex(ValueError, "checksum"):
            check(dist, "sample", "1")

    def test_wheel_description_matches_committed_readme(self) -> None:
        """即使包名、版本、代码和校验和都正确，也要识别过期的包说明或重复的说明字段。"""
        check = _VERIFY["check_files"]
        current = self.metadata()
        with redirect_stdout(StringIO()):
            check(self.write_candidate(current.replace(b"\n", b"\r\n")), "sample", "1")
        for invalid in (
            current.replace(self.files["ABOUT.md"], b"old description\n"),
            current.replace(self.files["ABOUT.md"], b""),
            current.replace(b"text/markdown", b"text/plain"),
            current.replace(b"Summary: Sample", b"Summary: Earlier"),
            current.replace(b">=3.12", b">=3.9"),
            b"Classifier: Development Status :: 3 - Alpha\n" + current,
            b"Description: stale\n" + current,
        ):
            with self.subTest(metadata=invalid), self.assertRaisesRegex(ValueError, "wheel"):
                check(self.write_candidate(invalid), "sample", "1")

    def test_sdist_metadata_matches_source_and_wheel(self) -> None:
        """源码发行包内的生成字段也要与项目配置、包说明和已核实的链接一致。"""
        for name, data in self.files.items():
            (self.root / name).write_bytes(data)
        info = self.root / "PKG-INFO"
        info.write_bytes(self.metadata())
        check = _VERIFY["check_sdist"]
        check(self.root, self.files, {})
        for invalid in (
            self.metadata().replace(self.files["ABOUT.md"], b"stale\n"),
            self.metadata().replace(b"Version: 1\n", b"Version: 2\n"),
            self.metadata(b"Project-URL: Repository, https://example.org/other\n"),
        ):
            info.write_bytes(invalid)
            with self.subTest(metadata=invalid), self.assertRaisesRegex(ValueError, "sdist"):
                check(self.root, self.files, {})

    def test_source_rejects_stale_files_even_when_names_match(self):
        """离线解压后允许 Windows 换行差异，但同名测试、源码、示例和文档的实际内容必须一致。"""
        check = _VERIFY["checked_source"]
        self.assertEqual(check(self.root, self.archive, "sample-1"), self.files)
        for name, data in self.files.items():
            with self.subTest(name=name):
                target = self.root / name
                target.write_bytes(data + b"# changed\n")
                with self.assertRaisesRegex(ValueError, "source mismatch"):
                    check(self.root, self.archive, "sample-1")
                target.write_bytes(data)
        (self.root / "tests/test_new.py").write_bytes(b"assert True")
        with self.assertRaisesRegex(ValueError, "source mismatch"):
            check(self.root, self.archive, "sample-1")

    def test_source_checks_nested_projects_without_scanning_virtual_environments(self):
        """新加入的包按自身目录组织源码。本地开发环境中的文件不能混进发行归档。"""
        package = self.root / "integrations/another"
        (package / "lib/adapter").mkdir(parents=True)
        (package / ".venv").mkdir()
        (package / ".venv/installed.py").write_text("local = 1")
        paths = ["integrations/another/pyproject.toml", "integrations/another/lib/adapter/__init__.py"]
        with ZipFile(self.archive, "a") as archive:
            for name in paths:
                (self.root / name).write_bytes(b"")
                archive.writestr(f"sample-1/{name}", b"")
        check = _VERIFY["checked_source"]
        check(self.root, self.archive, "sample-1")
        (package / "lib/forgotten.py").write_bytes(b"")
        with self.assertRaisesRegex(ValueError, "source mismatch"):
            check(self.root, self.archive, "sample-1")

    def test_sdist_only_allows_the_generated_project_links(self):
        """公开构建可以附加项目链接，不能借此改变测试或项目元数据。"""
        check = _VERIFY["check_sdist"]
        links = {"Repository": "https://github.com/example/sample"}
        suffix = b'\n[project.urls]\nRepository = "https://github.com/example/sample"\n'
        for name, data in self.files.items():
            (self.root / name).write_bytes(data)
        (self.root / "PKG-INFO").write_bytes(self.metadata(b"Project-URL: Repository, https://github.com/example/sample\n"))
        config = self.root / "pyproject.toml"
        config.write_bytes(self.files["pyproject.toml"] + suffix)
        check(self.root, self.files, links)
        with self.assertRaisesRegex(ValueError, "sdist mismatch"):
            check(self.root, self.files, {})
        config.write_bytes(self.files["pyproject.toml"] + b'version = "2"\n' + suffix)
        with self.assertRaisesRegex(ValueError, "sdist mismatch"):
            check(self.root, self.files, links)
        config.write_bytes(self.files["pyproject.toml"])
        (self.root / "tests/test_sample.py").write_bytes(b"assert False\n")
        with self.assertRaisesRegex(ValueError, "sdist mismatch"):
            check(self.root, self.files, {})
        (self.root / "tests/test_sample.py").write_bytes(self.files["tests/test_sample.py"])
        (self.root / "tests/test_extra.py").write_bytes(b"")
        with self.assertRaisesRegex(ValueError, "sdist mismatch"):
            check(self.root, self.files, {})

    def test_wheel_matches_package_payload(self):
        """相同版本的包少文件、多文件或正文变化都不能通过。"""
        check = _VERIFY["check_wheel_source"]
        package = {k.removeprefix("src/"): v for k, v in self.files.items() if k.startswith("src/")}
        for payload in (package, {"sample/__init__.py": b"VALUE = 1\n"},
                        {**package, "sample/extra.py": b""}, {**package, "sample/__init__.py": b"VALUE = 2\n"}):
            with self.subTest(files=tuple(payload)):
                path = self.root / "sample.whl"
                with ZipFile(path, "w") as z:
                    for name, data in payload.items():
                        z.writestr(name, data)
                with ZipFile(path) as z:
                    if payload == package:
                        check(z, "sample", self.files)
                    else:
                        with self.assertRaisesRegex(ValueError, "wheel mismatch"):
                            check(z, "sample", self.files)
