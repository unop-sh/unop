"""unop.install with local Git repositories and a private HOME."""

import os
import re
import subprocess
from pathlib import Path

import pytest
from unop import install
from unop.plugins import PluginError, discover

TOML = '[plugin]\nprovides = ["{id}"]\nentrypoint = "demo:Demo"\n'


@pytest.fixture(autouse=True)
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return tmp_path / "home/.config/unop/plugins"


def git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=cwd, check=True,
                   capture_output=True)


def commit(repo: Path, **files: str) -> None:
    for name, text in files.items():
        (repo / name.replace("_", ".")).write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "x")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "demo.git"
    path.mkdir()
    git(path, "init", "-q")
    commit(path, plugin_toml=TOML.format(id="runner:demo"), demo_py="raise SystemExit('imported')")
    return path


def test_add_list_update_remove(repo: Path, root: Path) -> None:
    path = install.add(str(repo))
    assert path == root / "demo" and "runner:demo" in discover()
    first = install.listing()[0]
    assert (first["name"], first["provides"], first["source"], first["changed"]) == ("demo", ["runner:demo"], str(repo), False)
    commit(repo, new_txt="1")
    install.update("demo")
    assert (path / "new.txt").exists() and install.listing()[0]["commit"] != first["commit"]
    install.remove("demo")
    assert install.listing() == [] and repo.exists()
    assert [item.name for item in root.parent.iterdir()] == ["plugins"]  # no temporary directory remains


def test_ref_can_be_a_branch_a_tag_or_a_commit(repo: Path) -> None:
    git(repo, "tag", "v1")
    git(repo, "branch", "stable")
    old = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True).stdout.strip()
    commit(repo, new_txt="1")
    for ref in ("v1", "stable", old):
        path = install.add(str(repo), ref=ref)
        assert install.listing()[0]["commit"] == old and not (path / "new.txt").exists()
        install.remove("demo")
    with pytest.raises(PluginError):
        install.add(str(repo), ref="absent")


@pytest.mark.parametrize("source", ["-u", "--upload-pack=x", "ext::sh -c id", "ext::x", "fd::17", "absent", "a b", "",
                                    "https://user:pw@example.invalid/x", "https://token@example.invalid/x"])
def test_unsafe_sources(source: str, root: Path) -> None:
    with pytest.raises(PluginError):
        install.add(source)
    assert install.listing() == []


@pytest.mark.parametrize("url", ["http://example.invalid/x", "git://example.invalid/x"])
def test_transport_without_authentication_is_refused(url: str) -> None:
    with pytest.raises(PluginError, match="not allowed"):
        install.add(url)


@pytest.mark.parametrize("ref", ["--detach", "a..b", "-x", "a b", "HEAD@{1}"])
def test_unsafe_refs(repo: Path, ref: str) -> None:
    with pytest.raises(PluginError):
        install.add(str(repo), ref=ref)


@pytest.mark.parametrize("text", ["", "[plugin]", TOML.format(id="demo"), TOML.format(id="other:demo"),
                                  TOML.format(id="runner:demo").replace("demo:Demo", "demo"),
                                  '[plugin]\nprovides = "runner:demo"\nentrypoint = "demo:Demo"\n'])
def test_bad_plugin_toml_does_not_land(repo: Path, root: Path, text: str) -> None:
    commit(repo, plugin_toml=text)
    with pytest.raises(PluginError):
        install.add(str(repo))
    assert list(root.iterdir()) == []


def test_each_kind_that_core_loads_can_be_installed() -> None:
    text = "".join(path.read_text(encoding="utf-8") for path in Path(install.__file__).parent.rglob("*.py"))
    loaded = set(re.findall(r"""plugins\.start\(\s*"(\w+)\"""", text)) | {"folder", "oauth_presets", "trigger"}
    assert {"runner", "storage", "compress", "archive", "executor"} <= loaded <= set(install.KINDS.split("|"))


@pytest.mark.parametrize("kind", ["folder", "oauth_presets", "compress", "archive"])
def test_install_of_a_kind(repo: Path, kind: str) -> None:
    commit(repo, plugin_toml=TOML.format(id=f"{kind}:demo"))
    install.add(str(repo))
    assert f"{kind}:demo" in discover()


def test_conflicts(repo: Path, tmp_path: Path) -> None:
    install.add(str(repo))
    with pytest.raises(PluginError, match="is installed"):
        install.add(str(repo))
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(repo), str(other)], check=True)
    with pytest.raises(PluginError, match="provides runner:demo"):
        install.add(str(other))


def test_update_keeps_local_work_and_the_old_version(repo: Path) -> None:
    path = install.add(str(repo))
    (path / "notes.txt").write_text("mine")
    with pytest.raises(PluginError, match="local changes"):
        install.update("demo")
    (path / "notes.txt").unlink()
    (path / "__pycache__").mkdir()
    (path / "__pycache__/demo.pyc").write_text("")
    commit(repo, plugin_toml="broken")
    with pytest.raises(PluginError):
        install.update("demo")
    assert "runner:demo" in discover()


@pytest.mark.parametrize("name", ["..", "../plugins", "/etc", "", ".", "absent", "link"])
def test_remove_stays_in_the_plugin_directory(repo: Path, root: Path, tmp_path: Path, name: str) -> None:
    install.add(str(repo))
    (tmp_path / "outside").mkdir()
    (root / "link").symlink_to(tmp_path / "outside")
    with pytest.raises(PluginError):
        install.remove(name)
    assert (root / "demo").exists() and (tmp_path / "outside").exists()


def test_repository_hooks_do_not_run(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    (hooks / "post-checkout").write_text(f"#!/bin/sh\ntouch {tmp_path}/ran\n")
    (hooks / "post-checkout").chmod(0o755)
    (tmp_path / "home").mkdir(exist_ok=True)
    (tmp_path / "home/.gitconfig").write_text(f"[core]\nhooksPath = {hooks}\n")
    install.add(str(repo))
    assert not (tmp_path / "ran").exists()


SHA = "0123456789abcdef0123456789abcdef01234567"
WEB = "https://git.example.com/o/r"


@pytest.mark.parametrize(("text", "url", "ref", "subdirectory", "tail"), [
    (WEB, WEB, None, "", ""),
    (WEB + ".git", WEB + ".git", None, "", ""),
    (WEB + "/", WEB, None, "", ""),
    (f"  {WEB}\n", WEB, None, "", ""),
    ("git.example.com/o/r", WEB, None, "", ""),
    ("git.example.com/o/r@v1.0.0", WEB, "v1.0.0", "", ""),
    (f"git+{WEB}.git@v1.0.0#subdirectory=plugins/unop-foo", WEB + ".git", "v1.0.0", "plugins/unop-foo", ""),
    (f"{WEB}@{SHA}", WEB, SHA, "", ""),
    (f"{WEB}@feature/x", WEB, "feature/x", "", ""),
    (f"{WEB}#subdirectory=plugins/unop-foo/", WEB, None, "plugins/unop-foo", ""),
    ("https://git.example.com:8443/o/r@v1", "https://git.example.com:8443/o/r", "v1", "", ""),
    ("https://git.example.com/@o/r", "https://git.example.com/@o/r", None, "", ""),
    ("https://git.example.com/@o/r@v1", "https://git.example.com/@o/r", "v1", "", ""),
    ("ssh://git@git.example.com/o/r.git", "ssh://git@git.example.com/o/r.git", None, "", ""),
    ("git+ssh://git@git.example.com:22/o/r.git@v1", "ssh://git@git.example.com:22/o/r.git", "v1", "", ""),
    ("git@git.example.com:o/r.git", "git@git.example.com:o/r.git", None, "", ""),
    ("git@git.example.com:o/r.git@v1#subdirectory=a/b", "git@git.example.com:o/r.git", "v1", "a/b", ""),
    ("file:///srv/r.git@v1", "file:///srv/r.git", "v1", "", ""),
    (f"{WEB}/tree/main", WEB, "main", "", ""),
    (f"{WEB}/tree/main#subdirectory=a", WEB, "main", "a", ""),
    (f"{WEB}/tree/v1/plugins/unop-foo", WEB, None, "", "v1/plugins/unop-foo"),
    (f"{WEB}/commit/{SHA}", WEB, SHA, "", ""),
    (f"{WEB}/releases/tag/foo/v1", WEB, "foo/v1", "", ""),
    ("https://git.example.com/g/sub/r/-/tree/main/a", "https://git.example.com/g/sub/r", None, "", "main/a"),
    ("https://git.example.com/g/sub/r/-/tags/v1", "https://git.example.com/g/sub/r", "v1", "", ""),
    (f"{WEB}/src/branch/main/a%2Bb", WEB, None, "", "main/a+b"),
    (f"{WEB}/src/commit/{SHA}", WEB, SHA, "", ""),
])
def test_parse(text: str, url: str, ref: str | None, subdirectory: str, tail: str) -> None:
    parsed = install.parse(text)
    assert parsed == install.Source(url, ref, subdirectory, tail)
    assert install.parse(str(parsed)) == parsed


@pytest.mark.parametrize(("text", "error"), [
    ("https://SECRET@git.example.com/o/r", "credential"),
    ("https://u:SECRET@git.example.com/o/r@v1", "credential"),
    ("ssh://git:SECRET@git.example.com/o/r", "credential"),
    ("git+https://u:SECRET@git.example.com/o/r", "credential"),
    ("u:SECRET@git.example.com/o/r", "not a Git URL"),
    ("u:SECRET@git.example.com:o/r", "not a Git URL"),
    (WEB + "?token=SECRET", r"remove the \?"),
    ("https://[SECRET/o/r", "not a Git URL"),
    ("http://git.example.com/o/r", "not allowed"),
    ("git://git.example.com/o/r", "not allowed"),
    ("git+http://git.example.com/o/r", "not allowed"),
    ("ext::sh -c id", "not a Git URL"),
    ("--upload-pack=x", "not a Git URL"),
    ("ssh://-oProxyCommand=x/o/r", "host name"),
    ("ssh://-x@git.example.com/o/r", "host name"),
    ("git@-oProxyCommand=x:o/r", "not a Git URL"),
    ("git@git.example.com:-x", "not a Git URL"),
    ("https://git.example.com\\@evil.example/o/r", "credential"),
    ("file://git.example.com/o/r", "host name"),
    ("git.example.com/r", "not a Git URL"),
    ("absent/o/r", "not a Git URL"),
    ("../absent/o/r", "not a Git URL"),
    (WEB + "\x1b[2J", "not a Git URL"),
    (WEB + "@", "not a Git ref"),
    (WEB + "@--detach", "not a Git ref"),
    (WEB + "@v1^{}", "not a Git ref"),
    (WEB + "#readme", "after #"),
    (WEB + "#subdirectory=", "not a directory"),
    (WEB + "#subdirectory=../x", "not a directory"),
    (WEB + "#subdirectory=a/%2e%2e/x", "not a directory"),
    (WEB + "#subdirectory=/etc", "not a directory"),
    (WEB + "#subdirectory=a\\b", "not a directory"),
    (WEB + "#subdirectory=C:/x", "not a directory"),
    (WEB + "#subdirectory=.git/info", "not a directory"),
    (WEB + "/blob/main/plugin.toml", "shows a file"),
    (WEB + "/tree/main@v1", "its own ref"),
    (WEB + "/tree/main/a%1b", "its own ref"),
    (WEB + "/tree/main/a#subdirectory=b", "its own folder"),
])
def test_parse_refuses(text: str, error: str) -> None:
    with pytest.raises(PluginError, match=error) as caught:
        install.parse(text)
    assert "SECRET" not in str(caught.value)


def test_two_refs() -> None:
    assert install.parse(WEB + "@v1", "v1").ref == "v1"
    with pytest.raises(PluginError, match="different"):
        install.parse(WEB + "@v1", "v2")


def test_core_names_no_forge() -> None:
    for file in Path(install.__file__).parent.rglob("*.py"):
        assert not [name for name in ("github.com", "gitlab.com", "bitbucket.org") if name in file.read_text(encoding="utf-8")], file


def head(repo: Path) -> str:
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def mono(tmp_path: Path) -> Path:
    path = tmp_path / "mono"
    (path / "plugins/unop-foo").mkdir(parents=True)
    git(path, "init", "-q", "-b", "main")
    (path / "plugins/unop-foo/plugin.toml").write_text(TOML.format(id="runner:foo"))
    commit(path, README_md="x", _gitattributes="* text eol=crlf\n")
    return path


def test_subdirectory_add_change_update(mono: Path, root: Path) -> None:
    git(mono, "tag", "v1.0.0")
    old = head(mono)
    commit(mono, new_txt="1")
    path = install.add(f"file://{mono}@v1.0.0#subdirectory=plugins/unop-foo")
    assert path == root / "unop-foo" and sorted(item.name for item in path.iterdir()) == [".git", "plugin.toml"]
    row = install.listing()[0]
    assert (row["commit"], row["ref"], row["subdirectory"], row["changed"]) == (old, "v1.0.0", "plugins/unop-foo", False)
    (path / "plugin.toml").write_text(TOML.format(id="runner:mine"))
    with pytest.raises(PluginError, match="local changes"):
        install.update("unop-foo")
    install.remove("unop-foo")
    path = install.add(f"{mono}#subdirectory=plugins/unop-foo")
    (mono / "plugins/unop-foo/more.txt").write_text("1")
    commit(mono)
    install.update("unop-foo")
    assert (path / "more.txt").exists() and install.listing()[0]["commit"] == head(mono)


@pytest.mark.parametrize("subdirectory", ["absent", "README.md", "link", "link/unop-foo"])
def test_subdirectory_must_be_a_real_directory(mono: Path, root: Path, subdirectory: str) -> None:
    (mono / "link").symlink_to("plugins")
    commit(mono)
    with pytest.raises(PluginError, match="no directory"):
        install.add(f"{mono}#subdirectory={subdirectory}")
    assert list(root.iterdir()) == []


def page(monkeypatch: pytest.MonkeyPatch, repo: Path, tail: str) -> Path:
    """Add from a page URL, but clone from a local repository."""
    real = install.parse
    monkeypatch.setattr(install, "parse", lambda text, ref=None: real(text, ref)._replace(url=str(repo)))
    return install.add(f"{WEB}/tree/{tail}")


def test_page_url_with_a_slash_in_the_ref(mono: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    git(mono, "branch", "feature/x")
    assert page(monkeypatch, mono, "feature/x/plugins/unop-foo").name == "unop-foo"
    assert install.listing()[0]["ref"] == "feature/x"


def test_page_url_with_two_possible_refs(mono: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    git(mono, "branch", "feature/x")
    git(mono, "tag", "feature")
    with pytest.raises(PluginError, match="2 refs"):
        page(monkeypatch, mono, "feature/x/plugins/unop-foo")


def test_commit_ids(repo: Path) -> None:
    old = head(repo)
    commit(repo, new_txt="1")
    git(repo, "branch", old)  # a branch with the name of a commit must not replace the commit
    for ref in (old, old[:10]):
        path = install.add(f"{repo}@{ref}")
        assert not (path / "new.txt").exists()
        assert (install.record(path)["commit"], install.record(path)["ref"]) == (old, old)
        install.remove("demo")
    with pytest.raises(PluginError, match="too short"):
        install.add(f"{repo}@{old[:5]}")


def test_a_branch_and_a_tag_with_one_name(repo: Path) -> None:
    git(repo, "tag", "v1")
    old = head(repo)
    commit(repo, new_txt="1")
    git(repo, "branch", "v1")
    with pytest.raises(PluginError, match="a branch and a tag"):
        install.add(f"{repo}@v1")
    assert install.record(install.add(f"{repo}@refs/tags/v1"))["commit"] == old


@pytest.mark.parametrize("target", ["/etc/passwd", "../../README.md", "../unop-bar", "self", "absent"])
def test_symlink_that_leaves_the_plugin(mono: Path, root: Path, target: str) -> None:
    (mono / "plugins/unop-foo/self").symlink_to(target)
    commit(mono)
    with pytest.raises(PluginError, match="leaves the plugin"):
        install.add(f"{mono}#subdirectory=plugins/unop-foo")
    assert list(root.iterdir()) == []


def test_symlink_that_stays_in_the_plugin(repo: Path) -> None:
    (repo / "link").symlink_to("demo.py")
    commit(repo)
    assert (install.add(str(repo)) / "link").is_symlink()


def test_failed_update_keeps_the_old_copy(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = install.add(str(repo))
    old = install.record(path)
    (repo / "out").symlink_to("/etc")
    commit(repo)
    with pytest.raises(PluginError, match="leaves the plugin"):
        install.update("demo")
    (repo / "out").unlink()
    commit(repo)
    real = Path.rename

    def rename(self: Path, target: Path) -> Path:
        if target == path and self.name != "old":
            raise OSError("disk")
        return real(self, target)
    monkeypatch.setattr(Path, "rename", rename)
    with pytest.raises(OSError, match="disk"):
        install.update("demo")
    assert install.record(path) == old and "runner:demo" in discover()


def test_filters_do_not_run(repo: Path, tmp_path: Path) -> None:
    commit(repo, _gitattributes="* filter=x\n")
    (tmp_path / "home").mkdir(exist_ok=True)
    (tmp_path / "home/.gitconfig").write_text(f'[filter "x"]\nsmudge = touch {tmp_path}/ran\nclean = touch {tmp_path}/ran\nrequired = true\n')
    install.add(str(repo))
    assert install.listing()[0]["changed"] is False and not (tmp_path / "ran").exists()


def test_submodules_are_not_cloned(repo: Path, mono: Path) -> None:
    git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(mono), "sub")
    commit(repo)
    assert list((install.add(str(repo)) / "sub").iterdir()) == []


def test_limits(repo: Path, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(install, "MAX_FILES", 3)
    with pytest.raises(PluginError, match="too large"):
        install.add(str(repo))
    monkeypatch.setattr(install, "MAX_FILES", 50_000)
    monkeypatch.setattr(install, "MAX_SECONDS", -1)
    with pytest.raises(PluginError, match="more than"):
        install.add(str(repo))
    assert os.listdir(root) == []


def test_git_error_cannot_control_the_terminal(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = tmp_path / "bin/git"
    fake.parent.mkdir()
    fake.write_text("#!/bin/sh\nprintf 'remote: \\033[2J https://u:SECRET@h/x' >&2\nexit 1\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake.parent), prepend=os.pathsep)
    with pytest.raises(PluginError) as caught:
        install.add(str(repo))
    assert "\x1b" not in str(caught.value) and "SECRET" not in str(caught.value)


def test_a_python_package_gets_a_clear_error(repo: Path) -> None:
    (repo / "plugin.toml").unlink()
    commit(repo, pyproject_toml="[project]\n")
    with pytest.raises(PluginError, match="Python package"):
        install.add(str(repo))
