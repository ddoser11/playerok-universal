"""One-time Linux migration. Run via SSH as root on the bot server."""
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path

OLD = Path("/root/playerokuniversal")
NEW = Path("/root/playerok-universal")
SERVICE = "playerokuniversal"
UNIT = Path("/etc/systemd/system/playerokuniversal.service")
CLI = Path("/usr/local/bin/pluniversal")


def run(*args, **kwargs):
    subprocess.run(args, check=True, stdin=subprocess.DEVNULL, **kwargs)


def output(*args):
    return subprocess.check_output(args, text=True, stdin=subprocess.DEVNULL).strip()


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def prop(name):
    return output("systemctl", "show", SERVICE, "-p", name, "--value")


def rewrite(path, text):
    # Keep the original file permissions and atomically replace the contents.
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as tmp:
        tmp.write(text)
        os.fchmod(tmp.fileno(), path.stat().st_mode & 0o777)
    os.replace(tmp.name, path)


def main():
    require(os.geteuid() == 0, "Запустите от root.")
    os.umask(0o077)
    for folder in (OLD, NEW):
        require(folder.resolve() == folder and (folder / "bot.py").is_file(), f"Проверьте {folder}")
    require(prop("WorkingDirectory") == str(OLD) and prop("FragmentPath") == str(UNIT),
            "Служба уже перенесена или использует нестандартные пути.")
    require(prop("ActiveState") == "active", "Старая служба должна работать перед переносом.")
    require((OLD / "bot_settings/config.json").is_file(), "Не найден действующий config.json.")
    require((NEW / ".git").is_dir() and output("git", "-C", NEW, "branch", "--show-current") == "main",
            "Нет локальной ветки main.")
    remote = output("git", "-C", NEW, "remote", "get-url", "origin")
    require(re.fullmatch(r"(?:https://github.com/|git@github.com:)ddoser11/playerok-universal(?:\.git)?", remote),
            "Проверьте origin — ожидается форк ddoser11.")
    for name in ("fazer_pubg", "fazer_stars"):
        require((NEW / "modules" / name / "__init__.py").is_file(), f"Нет модуля {name}")
    require(not os.path.ismount(OLD), "Старая папка является точкой монтирования.")
    files = [UNIT, CLI]
    for path in prop("DropInPaths").split():
        if str(OLD) in Path(path).read_text():
            require(path.startswith("/etc/systemd/system/"), "Нестандартные настройки службы.")
            files.append(Path(path))
    require(all(p.is_file() and not p.is_symlink() for p in files), "Проверьте службу и pluniversal.")
    require(str(OLD / "run.sh") in UNIT.read_text(), "Нестандартный запуск службы.")
    new_files = {p: p.read_text().replace(str(OLD), str(NEW)) for p in files}
    update = '''  update)
    set -e
    cd /root/playerok-universal
    test "$(git branch --show-current)" = main
    git pull --ff-only origin main
    ./venv/bin/python -m pip install -r requirements.txt
    systemctl restart playerokuniversal
    ;;'''
    new_files[CLI], count = re.subn(r"(?ms)^  update\)\n.*?^    ;;[ \t]*$", lambda m: update, new_files[CLI])
    require(count == 1, "Не удалось определить раздел update в pluniversal.")
    wrapper = (OLD / "run.sh").read_text().replace(str(OLD), str(NEW))
    require(str(NEW / "venv/bin/python") in wrapper, "Нестандартный run.sh.")
    for name in ("venv", "run.sh", "modules", "bot_data", "bot_settings", "logs", "modules_off", "modules_clients"):
        require(not (NEW / name).is_symlink() and not (OLD / name).is_symlink(), f"Проверьте ссылку {name}.")
    backup = Path(tempfile.mkdtemp(prefix="playerok-migration-", dir=OLD.parent))
    print("Закрытая копия:", backup, flush=True)
    for p in files:
        dest = backup / str(p).lstrip("/")
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, dest)
    for name in ("venv", "run.sh"):
        if (NEW / name).exists():
            (NEW / name).rename(backup / name)
    # A virtualenv contains absolute paths. Build it at the final location before downtime.
    run(OLD / "venv/bin/python", "-m", "venv", NEW / "venv")
    python = NEW / "venv/bin/python"
    run(python, "-m", "pip", "install", "-r", NEW / "requirements.txt", cwd=NEW)
    run(python, "-c", "import modules.fazer_pubg, modules.fazer_stars", cwd=NEW)
    (NEW / "run.sh").write_text(wrapper)
    (NEW / "run.sh").chmod(0o700)
    run("bash", "-n", NEW / "run.sh")
    exclude = NEW / ".git/info/exclude"
    exclude.parent.mkdir(exist_ok=True)
    with exclude.open("a") as out:
        out.write("\n/.env\n/venv/\n/run.sh\n/modules/*/module_data/\n")
    moved = []
    try:
        run("systemctl", "stop", SERVICE)
        with tarfile.open(backup / "previous.tar.gz", "w:gz") as archive:
            archive.add(OLD, arcname=OLD.name)
        for name in ("bot_settings", "bot_data", "logs", "modules_off", "modules_clients", ".env"):
            if name == ".env" and not (OLD / name).is_file():
                continue
            if (NEW / name).exists():
                (NEW / name).rename(backup / name)
            if (OLD / name).exists():
                (OLD / name).rename(NEW / name)
                moved.append(name)
        if (OLD / "modules").is_dir():
            for src in (OLD / "modules").iterdir():
                if src.name == "__pycache__":
                    continue
                dst = NEW / "modules" / src.name
                if not dst.exists():
                    if src.is_dir():
                        shutil.copytree(src, dst, symlinks=True)
                    else:
                        shutil.copy2(src, dst)
                elif src.is_dir() and dst.is_dir():
                    for sub in ("module_settings", "module_data"):
                        if (src / sub).is_dir():
                            if (dst / sub).exists():
                                (dst / sub).rename(backup / (src.name + "-" + sub))
                            shutil.copytree(src / sub, dst / sub, symlinks=True)
        for p, content in new_files.items():
            rewrite(p, content)
        run("bash", "-n", CLI)
        run("systemctl", "daemon-reload")
        require(prop("WorkingDirectory") == str(NEW), "Служба не приняла новый путь.")
        run("systemctl", "start", SERVICE)
        pid = prop("MainPID")
        time.sleep(12)
        require(pid.isdecimal() and int(pid) > 0 and prop("ActiveState") == "active"
                and prop("MainPID") == pid and Path("/proc", pid, "cwd").resolve() == NEW,
                "Запуск не подтверждён.")
    except BaseException:
        print("Возвращаю прежнюю службу.", flush=True)
        run("systemctl", "stop", SERVICE)
        for p in files:
            shutil.copy2(backup / str(p).lstrip("/"), p)
        for name in moved:
            (NEW / name).rename(OLD / name)
        run("systemctl", "daemon-reload")
        run("systemctl", "start", SERVICE)
        raise
    print("Служба запущена из", NEW, flush=True)
    # Remove only the installation archived above, never follow a replacement symlink.
    require(OLD.is_dir() and not OLD.is_symlink() and (OLD / "run.sh").is_file()
            and (backup / "previous.tar.gz").stat().st_size > 0, "Проверьте старую папку вручную.")
    shutil.rmtree(OLD)
    print("Старая папка удалена. Проверьте /stars и /pubg в Telegram.")


if __name__ == "__main__":
    main()
