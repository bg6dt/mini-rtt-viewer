"""FR-23 多开契约:未显式 --port 时默认端口被占自动向后换端口;显式指定则固定。

纪律同 qa_server.py:一律临时 APPDATA + RTT_PREFS_FILE 隔离,不碰真实用户偏好;
RTT_WEB_NO_BROWSER=1 禁止拉起浏览器;prefs 里写一个"刚刚检查过"的时间戳,
避免正式 exe 走 24 小时自动更新检查去打真实 GitHub。

本文件不复用 qa_server.PORT(18099):FR-23 的自动换端口只在「未显式 --port」
分支生效,而那条分支固定从 8686 起步,必须真的占住 8686 才能观察到换端口。
"""

import json
import os
import socket
import subprocess
import time
import urllib.request
from pathlib import Path

import pytest

from qa_server import EXE

DEFAULT_PORT = 8686
BUMPED_PORT = 8687
# 显式端口固定性的用例:另选冷门端口,不碰 QA 固定 18099 与默认端口段
EXPLICIT_PORT = 18095
READY_TIMEOUT = 20.0
ROOT = Path(__file__).resolve().parents[2]


def port_is_free(port: int) -> bool:
    s = socket.socket()
    s.settimeout(0.4)
    try:
        s.connect(("127.0.0.1", port))
        return False
    except OSError:
        return True
    finally:
        s.close()


def spawn(tmp_path: Path, args: list[str]) -> subprocess.Popen:
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "prefs.json").write_text(
        json.dumps(
            {
                "chip_name": "STM32F103C8",
                "update_last_check_unix": int(time.time()),
            }
        ),
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "APPDATA": str(tmp_path),
        "RTT_PREFS_FILE": str(tmp_path / "prefs.json"),
        "RTT_LOG_DIR": str(tmp_path / "logs"),
        "RTT_WEB_NO_BROWSER": "1",
    }
    return subprocess.Popen(
        [str(EXE), "--no-window", *args],
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def wait_http(port: int, proc: subprocess.Popen, timeout: float = READY_TIMEOUT) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            return False
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=1)
            return True
        except Exception:
            time.sleep(0.3)
    return False


def shutdown(proc: subprocess.Popen) -> tuple[str, str]:
    """收掉一个**本应仍在运行**的实例(占端口的 holder、已就绪的 second)。"""
    proc.terminate()
    try:
        out, err = proc.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, err = proc.communicate(timeout=5)
    return out or "", err or ""


def wait_exit(
    proc: subprocess.Popen, timeout: float = READY_TIMEOUT
) -> tuple[int, str, str]:
    """等一个**应当自行退出**的进程跑完,再取回 (退出码, stdout, stderr)。

    这里绝不能用 shutdown():Windows 上 Popen 返回只表示进程已创建,此刻
    terminate() 会在子进程还没来得及打印诊断之前就把它杀掉,拿到的输出必然
    是空的(CI 上实测 stdout='' stderr='' 就是这么来的;而同文件里先等
    wait_http 就绪再 shutdown 的用例拿得到输出,恰好印证)。超时(说明它没按
    预期退出,例如竟然绑定成功并开始服务)才强杀,并以失败收场而不是干等。
    """
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        raise AssertionError(f"进程未按预期自行退出(pid={proc.pid})") from None
    return proc.returncode, out or "", err or ""


def test_fr23_explicit_port_is_fixed(tmp_path):
    """显式 --port 即契约:被占用必须报错退出,绝不静默换到别的端口。"""
    if not port_is_free(EXPLICIT_PORT):
        pytest.skip(f"{EXPLICIT_PORT} 已被本机其他程序占用")

    holder = spawn(tmp_path / "a", ["--port", str(EXPLICIT_PORT)])
    try:
        assert wait_http(EXPLICIT_PORT, holder), "占用端口的实例未就绪"
        # 同端口的第二个实例:显式指定 → 占用即失败(非零退出 + 提示)。
        # 它会**自行退出**,所以必须用 wait_exit 等它跑完再取输出:spawn 后
        # 立刻 terminate 会抢在它打印诊断之前把它杀掉,stdout/stderr 恒为空
        # (CI 首跑即踩到)。wait_exit 超时会强杀并断言失败,不留活口。
        loser = spawn(tmp_path / "b", ["--port", str(EXPLICIT_PORT)])
        code, out, err = wait_exit(loser)
        assert "已有实例" in out + err, f"应提示端口已被占用:stdout={out!r} stderr={err!r}"
        assert code != 0, f"端口被占用应以非零码退出,实测 {code}"
    finally:
        shutdown(holder)


def test_fr23_default_port_bumps_for_second_instance(tmp_path):
    """未显式 --port:8686 被占时第二个实例落到 8687,/api/addr 与之一致。"""
    for port in (DEFAULT_PORT, BUMPED_PORT):
        if not port_is_free(port):
            pytest.skip(f"{port} 已被本机其他程序占用,无法验证自动换端口")

    first = spawn(tmp_path / "a", [])  # 不带 --port = 走默认端口
    second = None
    try:
        assert wait_http(DEFAULT_PORT, first), "首实例未在 8686 就绪"
        second = spawn(tmp_path / "b", [])  # 同样不带 --port
        assert wait_http(BUMPED_PORT, second), (
            "第二个未显式 --port 的实例应自动落到 8687"
        )
        addr = json.load(
            urllib.request.urlopen(f"http://127.0.0.1:{BUMPED_PORT}/api/addr", timeout=2)
        )
        assert addr["port"] == BUMPED_PORT, (
            f"/api/addr 应回报实际生效端口 {BUMPED_PORT}:实测 {addr['port']}"
        )
        # 首实例仍在 8686 上服务(没被顶掉)
        assert wait_http(DEFAULT_PORT, first)
        # 换端口必须对用户可见:漂移的那个实例在控制台留一行
        out, _err = shutdown(second)
        second = None
        assert "已被占用" in out and str(BUMPED_PORT) in out, (
            f"换端口后应打印实际地址:stdout={out!r}"
        )
    finally:
        if second is not None:
            shutdown(second)
        shutdown(first)
