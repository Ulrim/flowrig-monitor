"""설치 스크립트의 운영체제 확인: 확인해 보지 못한 조합은 막지 않고 알리기만 한다."""

from tests.test_deploy import pi  # noqa: F401


def write_os_release(root, codename):
    (root / "etc").mkdir(parents=True, exist_ok=True)
    (root / "etc/os-release").write_text(
        f'PRETTY_NAME="Debian GNU/Linux"\nVERSION_CODENAME={codename}\nID=debian\n',
        encoding="utf-8",
    )


def test_install_warns_on_an_untested_os_but_still_installs(pi):  # noqa: F811
    write_os_release(pi.root, "trixie")
    done = pi.run()
    assert done.returncode == 0, done.stdout + done.stderr
    assert "Bookworm이 아닙니다(trixie)" in done.stdout
    assert "확인이 필요한 항목" in done.stdout  # 끝의 요약에도 다시 나온다
    assert pi.app.resolve().is_dir()


def test_install_is_quiet_about_the_os_on_bookworm(pi):  # noqa: F811
    write_os_release(pi.root, "bookworm")
    done = pi.run()
    assert done.returncode == 0, done.stdout + done.stderr
    assert "Bookworm이 아닙니다" not in done.stdout
