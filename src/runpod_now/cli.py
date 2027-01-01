"""Rich + Typer cross-platform CLI for runpod_now (macOS & Windows)."""

from __future__ import annotations

import platform
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from runpod_now import __version__
from runpod_now.bootstrap import bootstrap_environment, ensure_ssh_keypair
from runpod_now.config import (
    AppConfig,
    default_config_dir,
    find_config_file,
    load_config,
    save_config,
)
from runpod_now.desktop import install_desktop_launcher, launch_desktop_app
from runpod_now.moonlight import auto_pair_moonlight, find_moonlight_executable, launch_moonlight
from runpod_now.packaging import build_standalone_installer
from runpod_now.providers.runpod import RunPodProvider
from runpod_now.session import SessionManager
from runpod_now.state import StateStore
from runpod_now.sync.archive import sha256_file
from runpod_now.sync.vault import SaveVault
from runpod_now.ui.server import start_ui_server

app = typer.Typer(
    name="runpod-now",
    help="GeForce Now benzeri kişisel RunPod GPU bulut oyun orkestratörü (macOS & Windows).",
    no_args_is_help=True,
)
saves_app = typer.Typer(help="Yerel save kasasını (vault) yönet.")
app.add_typer(saves_app, name="saves")

console = Console()


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"runpod-now {__version__}")
        raise typer.Exit()


@app.callback()
def _root_callback(
    version: Annotated[
        bool | None,
        typer.Option(
            "--version",
            "-V",
            callback=_version_callback,
            is_eager=True,
            help="Sürüm bilgisini göster ve çık.",
        ),
    ] = None,
) -> None:
    """runpod_now CLI."""
    return None


def _load(config_path: Path | None) -> AppConfig:
    return load_config(config_path)


@app.command()
def init(
    output: Annotated[
        Path | None,
        typer.Option("--output", "-o", help="config.yaml hedef yolu (varsayılan: OS config dizini)."),
    ] = None,
    force: Annotated[
        bool,
        typer.Option("--force", help="Mevcut config.yaml dosyasının üzerine yaz."),
    ] = False,
    skip_moonlight: Annotated[
        bool,
        typer.Option("--skip-moonlight", help="Moonlight otomatik indirme adımını atla."),
    ] = False,
) -> None:
    """Sıfır ek kurulum: config.yaml, gömülü SSH anahtarı ve Moonlight istemcisini otomatik kur."""
    target = output or (default_config_dir() / "config.yaml")
    if target.exists() and force:
        save_config(AppConfig(), target)

    status = bootstrap_environment(
        config_path=target,
        install_moonlight=not skip_moonlight,
        progress_cb=lambda msg, pct: console.print(f"[dim]• ({pct}%) {msg}[/dim]"),
    )
    cfg = load_config(status.config_path)
    vault_dir = cfg.saves.resolve_vault_dir()
    vault_dir.mkdir(parents=True, exist_ok=True)

    table = Table(title=f"Otomatik Kurulum Özeti ({platform.system()})")
    table.add_column("Bileşen", style="cyan")
    table.add_column("Durum")
    table.add_row("Config Dosyası", str(status.config_path))
    table.add_row("Yerel Save Kasası", str(vault_dir))
    table.add_row(
        "Gömülü SSH Anahtarı",
        f"[green]Hazır[/green] ({status.ssh_private_key})",
    )
    table.add_row(
        "Gömülü Moonlight",
        f"[green]Hazır[/green] ({status.moonlight_executable})"
        if status.moonlight_executable
        else "[yellow]Atlandı[/yellow]",
    )
    table.add_row(
        "RunPod API Anahtarı",
        "[green]Ayarlı[/green]"
        if cfg.provider.resolved_api_key()
        else "[yellow]Uygulama ilk ekranından girilecek[/yellow]",
    )
    console.print(table)


@app.command()
def gpus(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    all_gpus: Annotated[bool, typer.Option("--all", help="Bütçe üstündeki GPU'ları da göster.")] = False,
) -> None:
    """RunPod üzerinde müsait GPU'ları ve saatlik ücretlerini listele."""
    cfg = _load(config)
    provider = RunPodProvider(cfg.provider.resolved_api_key())
    try:
        offers = provider.list_gpu_offers(cfg.provider.cloud_type)
    finally:
        provider.close()

    table = Table(title=f"RunPod GPU Kataloğu ({cfg.provider.cloud_type.value})")
    table.add_column("GPU", style="cyan")
    table.add_column("VRAM", justify="right")
    table.add_column("Community $/saat", justify="right")
    table.add_column("Secure $/saat", justify="right")
    table.add_column("Durum")

    for offer in sorted(offers, key=lambda o: o.price_for(cfg.provider.cloud_type) or 999.0):
        price = offer.price_for(cfg.provider.cloud_type)
        if not all_gpus:
            if not offer.available or price is None or price > cfg.provider.max_hourly_price_usd:
                continue
            if offer.vram_gb < cfg.provider.min_vram_gb:
                continue
        status = "[green]Uygun[/green]" if offer.available else "[red]Dolu[/red]"
        table.add_row(
            offer.display_name,
            f"{offer.vram_gb} GB",
            f"${offer.community_price_usd:.3f}" if offer.community_price_usd else "-",
            f"${offer.secure_price_usd:.3f}" if offer.secure_price_usd else "-",
            status,
        )
    console.print(table)


@app.command()
def up(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    gpu: Annotated[str | None, typer.Option("--gpu", help="Belirli bir GPU modeli seç (ör. 'RTX 3090').")] = None,
    datacenter: Annotated[str | None, typer.Option("--datacenter", "--dc", help="RunPod veri merkezi (ör. EU-RO-1).")] = None,
    no_moonlight: Annotated[bool, typer.Option("--no-moonlight", help="Moonlight'ı otomatik açma.")] = False,
) -> None:
    """Ephemeral GPU pod başlat, yerel save'leri yükle ve Moonlight ile bağlan."""
    cfg = _load(config)
    manager = SessionManager(cfg, log_fn=lambda msg: console.print(f"[dim]• {msg}[/dim]"))
    try:
        result = manager.up(
            gpu_override=gpu,
            datacenter=datacenter,
            auto_launch_moonlight=not no_moonlight,
        )
    except Exception as exc:
        console.print(f"[bold red]Başlatma hatası:[/bold red] {exc}")
        raise typer.Exit(code=1)

    pod = result.session.pod
    sun_user = result.session.metadata.get("sunshine_user") or "gamer"
    sun_pass = result.session.metadata.get("sunshine_password") or ""
    lines = [
        f"[bold]Pod ID:[/bold] {pod.pod_id}",
        f"[bold]GPU:[/bold] {pod.gpu_name} (${pod.hourly_price_usd:.3f}/saat)",
        f"[bold]Bölge:[/bold] {pod.datacenter_id or 'auto'}",
        f"[bold]Moonlight Host:[/bold] {result.moonlight_host}",
        f"[bold]Sunshine Web UI (İlk PIN Eşleştirme):[/bold] {result.moonlight_web_ui or 'N/A'}",
    ]
    if sun_pass:
        lines.append(f"[bold]Sunshine Web Girişi:[/bold] {sun_user} / {sun_pass}")
    lines.extend(
        [
            f"[bold]Yüklenen Save Snapshot:[/bold] {result.hydrated_snapshot_id or 'Yok (temiz başlangıç)'}",
            f"[bold]Moonlight:[/bold] {result.moonlight_message}",
        ]
    )
    console.print(Panel("\n".join(lines), title="Oyun Oturumu Hazır", border_style="green"))


@app.command()
def ui(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    browser: Annotated[
        bool,
        typer.Option("--browser", help="Masaüstü penceresi yerine web tarayıcısında aç."),
    ] = False,
    host: Annotated[str, typer.Option("--host", help="Tarayıcı modu için yerel adres.")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port", "-p", help="Tarayıcı modu için port.")] = 8765,
    no_browser: Annotated[bool, typer.Option("--no-browser", help="Tarayıcı modunda sekme açma.")] = False,
) -> None:
    """GeForce NOW tarzı masaüstü uygulamasını başlat (macOS Cocoa/WebKit & Windows WebView2)."""
    if browser:
        console.print(
            Panel(
                f"[bold green]runpod_now Web Modu çalışıyor:[/bold green] http://{host}:{port}\n"
                "[dim]Durdurmak için Ctrl+C tuşlarına basın.[/dim]",
                title="Tarayıcı Modu",
                border_style="cyan",
            )
        )
        start_ui_server(config_path=config, host=host, port=port, open_browser=not no_browser)
        return

    launch_desktop_app(config_path=config)


@app.command("desktop")
def desktop_cmd(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
) -> None:
    """Bağımsız masaüstü uygulaması penceresini başlat (`runpod-now ui` ile aynı)."""
    launch_desktop_app(config_path=config)


@app.command("install-desktop")
def install_desktop_cmd(
    target_dir: Annotated[
        Path | None,
        typer.Option(
            "--dir",
            "-d",
            help="Kısayol/Uygulama paketi hedef dizini (macOS varsayılan: ~/Applications, Windows: Desktop).",
        ),
    ] = None,
) -> None:
    """macOS (.app paketi) veya Windows (konsolsuz kısayol) çift tıklanabilir masaüstü başlatıcısı oluştur."""
    created = install_desktop_launcher(target_dir=target_dir)
    console.print(
        Panel(
            f"[bold green]Masaüstü uygulaması oluşturuldu:[/bold green] {created}\n"
            "[dim]Finder / Spotlight veya Masaüstü üzerinden çift tıklayarak doğrudan açabilirsiniz.[/dim]",
            title="Masaüstü Kurulumu Tamamlandı",
            border_style="green",
        )
    )


@app.command()
def status(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    refresh: Annotated[bool, typer.Option("--refresh/--no-refresh", help="RunPod API ile durumu doğrula.")] = True,
) -> None:
    """Aktif oyun oturumunu, süresini ve anlık tahmini maliyeti göster."""
    cfg = _load(config)
    store = StateStore()
    active = SessionManager(cfg, state_store=store).reconcile_active_session() if refresh else store.get_active()
    if active is None:
        console.print("[yellow]Aktif oturum bulunmuyor.[/yellow]")
        return

    pod = active.pod
    sun_user = active.metadata.get("sunshine_user") or "gamer"
    sun_pass = active.metadata.get("sunshine_password") or ""
    lines = [
        f"[bold]Oturum ID:[/bold] {active.session_id}",
        f"[bold]Pod ID:[/bold] {pod.pod_id}",
        f"[bold]GPU:[/bold] {pod.gpu_name} (${pod.hourly_price_usd:.3f}/saat)",
        f"[bold]Public IP / SSH:[/bold] {pod.public_ip}:{pod.ssh_port}",
        f"[bold]Moonlight Adresi:[/bold] {pod.moonlight_endpoint() or 'N/A'}",
        f"[bold]Sunshine Web UI:[/bold] {pod.sunshine_web_url() or 'N/A'}",
    ]
    if sun_pass:
        lines.append(f"[bold]Sunshine Web Girişi:[/bold] {sun_user} / {sun_pass}")
    lines.extend(
        [
            f"[bold]Geçen Süre:[/bold] {active.current_duration_minutes():.1f} dakika",
            f"[bold]Anlık Tahmini Maliyet:[/bold] ${active.current_estimated_cost():.4f}",
            f"[bold]Son Save Snapshot:[/bold] {active.last_snapshot_id or 'Yok'}",
        ]
    )
    console.print(Panel("\n".join(lines), title="Aktif Oturum", border_style="cyan"))


@app.command()
def sync(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    note: Annotated[str, typer.Option("--note", help="Snapshot açıklaması.")] = "manual-checkpoint",
) -> None:
    """Oyunu kapatmadan anlık save yedeği (checkpoint) al."""
    cfg = _load(config)
    manager = SessionManager(cfg, log_fn=lambda msg: console.print(f"[dim]• {msg}[/dim]"))
    try:
        manifest = manager.sync_checkpoint(note=note)
    except Exception as exc:
        console.print(f"[bold red]Yedekleme hatası:[/bold red] {exc}")
        raise typer.Exit(code=1)

    console.print(
        f"[green]Checkpoint kaydedildi:[/green] {manifest.snapshot_id} "
        f"({manifest.file_count} dosya, {manifest.size_bytes} bayt, SHA-256 doğrulandı)"
    )


@app.command()
def down(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    skip_backup: Annotated[bool, typer.Option("--skip-backup", help="Save almadan pod'u kapat.")] = False,
    force_terminate: Annotated[
        bool,
        typer.Option("--force-terminate", help="Yedekleme başarısız olsa bile pod'u sonlandır."),
    ] = False,
) -> None:
    """Steam'i temizce kapat, save'leri yerel bilgisayara yedekle ve pod'u sonlandır."""
    cfg = _load(config)
    manager = SessionManager(cfg, log_fn=lambda msg: console.print(f"[dim]• {msg}[/dim]"))
    try:
        res = manager.down(skip_backup=skip_backup, force_terminate=force_terminate)
    except Exception as exc:
        console.print(f"[bold red]Kapatma durduruldu:[/bold red] {exc}")
        raise typer.Exit(code=1)

    save_info = (
        f"{res.saved_manifest.snapshot_id} (Steam Cloud={res.saved_manifest.steam_cloud_synced}, "
        f"Oyunlar={', '.join(res.saved_manifest.ludusavi_games) or 'Genel'})"
        if res.saved_manifest
        else "Atlandı"
    )
    lines = [
        f"[bold]Pod Sonlandırıldı:[/bold] {'Evet' if res.pod_terminated else 'Hayır'}",
        f"[bold]Yedeklenen Save:[/bold] {save_info}",
        f"[bold]Toplam Süre:[/bold] {res.duration_minutes:.1f} dakika",
        f"[bold]Tahmini Oturum Maliyeti:[/bold] ${res.estimated_cost_usd:.4f}",
    ]
    console.print(Panel("\n".join(lines), title="Oturum Güvenle Kapatıldı", border_style="green"))


@app.command()
def recover(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    terminate_all: Annotated[
        bool,
        typer.Option("--terminate-all", help="Bulunan tüm yetim runpod-now pod'larını sonlandır."),
    ] = False,
) -> None:
    """RunPod hesabında açık unutulmuş (yetim) runpod-now pod'larını kontrol et ve temizle."""
    cfg = _load(config)
    manager = SessionManager(cfg)
    orphans = manager.find_orphan_pods()
    if not orphans:
        console.print("[green]Açık unutulmuş runpod-now pod'u bulunamadı.[/green]")
        return

    table = Table(title="Çalışan runpod-now Pod'ları")
    table.add_column("Pod ID", style="cyan")
    table.add_column("Ad")
    table.add_column("GPU")
    table.add_column("Durum")
    table.add_column("$/saat", justify="right")
    for pod in orphans:
        table.add_row(pod.pod_id, pod.name, pod.gpu_name, pod.status, f"${pod.hourly_price_usd:.3f}")
    console.print(table)

    if terminate_all:
        for pod in orphans:
            manager.provider.terminate_pod(pod.pod_id)
            console.print(f"[red]Sonlandırıldı:[/red] {pod.pod_id}")


@app.command()
def moonlight(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    pair: Annotated[bool, typer.Option("--pair", help="Bağlanmak yerine PIN eşleştirme başlat.")] = False,
    app_name: Annotated[str | None, typer.Option("--app", help="Uygulama adı (varsayılan: Steam).")] = None,
) -> None:
    """Aktif oturum için Moonlight istemcisini aç."""
    cfg = _load(config)
    store = StateStore()
    active = store.get_active()
    endpoint = active.pod.moonlight_endpoint() if active else None
    if active is None or not endpoint:
        console.print("[red]Aktif oturum veya Moonlight bağlantı adresi bulunamadı.[/red]")
        raise typer.Exit(code=1)

    sun_user = str(active.metadata.get("sunshine_user") or "gamer")
    sun_pass = str(active.metadata.get("sunshine_password") or "")
    sun_web = active.pod.sunshine_web_url()
    already_paired = bool(active.metadata.get("moonlight_paired", False))

    if pair:
        if sun_pass and sun_web:
            ok, msg = auto_pair_moonlight(
                endpoint,
                cfg.moonlight,
                sunshine_web_url=sun_web,
                sunshine_user=sun_user,
                sunshine_password=sun_pass,
                log_fn=lambda m: console.print(f"[dim]• {m}[/dim]"),
            )
            active.metadata["moonlight_paired"] = bool(ok)
            store.set_active(active)
        else:
            ok, msg = launch_moonlight(endpoint, cfg.moonlight, app_name=app_name, pair_only=True)
        color = "green" if ok else "yellow"
        console.print(f"[{color}]{msg}[/{color}]")
        return

    if not already_paired and sun_pass and sun_web:
        pair_ok, pair_msg = auto_pair_moonlight(
            endpoint,
            cfg.moonlight,
            sunshine_web_url=sun_web,
            sunshine_user=sun_user,
            sunshine_password=sun_pass,
            log_fn=lambda m: console.print(f"[dim]• {m}[/dim]"),
        )
        active.metadata["moonlight_paired"] = bool(pair_ok)
        store.set_active(active)
        if not pair_ok:
            console.print(f"[yellow]{pair_msg}[/yellow]")
            return

    ok, msg = launch_moonlight(endpoint, cfg.moonlight, app_name=app_name, pair_only=False)
    color = "green" if ok else "yellow"
    console.print(f"[{color}]{msg}[/{color}]")


@app.command("doctor")
def doctor(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    online: Annotated[
        bool,
        typer.Option("--online/--no-online", help="RunPod API hesabını çevrimiçi doğrula."),
    ] = True,
) -> None:
    """Kurulum, SSH anahtarı, Moonlight, yerel save kasası ve RunPod bağlantısını denetle."""
    cfg_located = find_config_file(config)
    cfg = _load(config)
    table = Table(title=f"runpod_now Sistem Denetimi (v{__version__} · {platform.system()})")
    table.add_column("Bileşen", style="cyan")
    table.add_column("Durum")
    table.add_column("Detay")

    # 1. Config
    if cfg_located is not None and cfg_located.exists():
        table.add_row("Yapılandırma", "[green]OK[/green]", str(cfg_located))
    else:
        table.add_row("Yapılandırma", "[yellow]Varsayılan[/yellow]", f"Oluşturulacak: {default_config_dir() / 'config.yaml'}")

    # 2. SSH Keypair
    priv = cfg.ssh.resolve_private_key()
    pub = cfg.ssh.resolve_public_key()
    if priv and pub:
        table.add_row("SSH Anahtarı", "[green]OK[/green]", str(priv))
    else:
        try:
            gen_priv, _gen_pub, _created = ensure_ssh_keypair(cfg)
            table.add_row("SSH Anahtarı", "[green]Oluşturuldu[/green]", str(gen_priv))
        except Exception as exc:
            table.add_row("SSH Anahtarı", "[red]Eksik[/red]", str(exc))

    # 3. Moonlight
    ml_exe = find_moonlight_executable(cfg.moonlight.executable_path)
    if ml_exe is not None:
        table.add_row("Moonlight İstemcisi", "[green]OK[/green]", str(ml_exe))
    else:
        table.add_row("Moonlight İstemcisi", "[yellow]Bulunamadı[/yellow]", "İlk açılışta otomatik indirilecek")

    # 4. Save Vault integrity
    vault_dir = cfg.saves.resolve_vault_dir()
    vault = SaveVault(vault_dir, max_snapshots=cfg.saves.max_snapshots)
    latest = vault.get_latest()
    if latest is not None:
        manifest, arc_path = latest
        if sha256_file(arc_path).lower() == manifest.sha256.lower():
            table.add_row("Yerel Save Kasası", "[green]OK[/green]", f"{manifest.snapshot_id} (SHA-256 doğrulandı)")
        else:
            table.add_row("Yerel Save Kasası", "[red]Hatalı SHA-256[/red]", f"{manifest.snapshot_id} bozuk olabilir")
    else:
        table.add_row("Yerel Save Kasası", "[green]Hazır[/green]", f"{vault_dir} (henüz snapshot yok)")

    # 5. Docker image
    if cfg.provider.is_placeholder_image():
        table.add_row("Docker İmajı", "[yellow]Ayarlanmadı[/yellow]", cfg.provider.docker_image)
    else:
        table.add_row("Docker İmajı", "[green]OK[/green]", cfg.provider.docker_image)

    # 6. RunPod API key & optional online verification
    api_key = cfg.provider.resolved_api_key()
    if not api_key:
        table.add_row("RunPod API", "[yellow]Ayarlanmadı[/yellow]", "RUNPOD_API_KEY veya Ayarlar'dan girin")
    elif not online:
        table.add_row("RunPod API", "[green]Tanımlı[/green]", "Çevrimiçi kontrol atlandı (--no-online)")
    else:
        provider = RunPodProvider(api_key)
        try:
            info = provider.verify_credentials(cfg.provider.cloud_type)
            bal = f"${info['balance_usd']:.2f}" if info.get("balance_usd") is not None else "N/A"
            detail = f"Bakiye: {bal} · {info['available_gpus']}/{info['total_gpus']} GPU müsait"
            table.add_row("RunPod API", "[green]OK[/green]", detail)
        except Exception as exc:
            table.add_row("RunPod API", "[red]Hata[/red]", str(exc))
        finally:
            provider.close()

    console.print(table)


@app.command("build-installer")
def build_installer_cmd(
    no_embed_moonlight: Annotated[
        bool,
        typer.Option("--no-embed-moonlight", help="Moonlight ikilisini pakete gömmek yerine ilk açılışta indir."),
    ] = False,
) -> None:
    """Python, Moonlight ve arayüzü tek pakette birleştiren bağımsız kurulum dosyası (.dmg / Setup.exe) üret."""
    artifact = build_standalone_installer(
        embed_moonlight=not no_embed_moonlight,
        log_fn=lambda msg: console.print(f"[cyan]{msg}[/cyan]"),
    )
    console.print(
        Panel(
            f"[bold green]Bağımsız kurulum paketi hazır:[/bold green] {artifact}\n"
            "[dim]Bu paketi kurduğunuzda Python, SSH veya Moonlight için hiçbir ek kurulum gerekmez.[/dim]",
            title="Installer Üretildi",
            border_style="green",
        )
    )


@saves_app.command("list")
def saves_list(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
) -> None:
    """Yerel kasadaki tüm save snapshot'larını listele."""
    cfg = _load(config)
    vault = SaveVault(cfg.saves.resolve_vault_dir(), max_snapshots=cfg.saves.max_snapshots)
    snaps = vault.list_snapshots()
    latest = vault.get_latest()
    latest_id = latest[0].snapshot_id if latest else None

    if not snaps:
        console.print(f"[yellow]Yerel kasada henüz save bulunmuyor:[/yellow] {vault.root_dir}")
        return

    table = Table(title=f"Yerel Save Kasası ({vault.root_dir})")
    table.add_column("Snapshot ID", style="cyan")
    table.add_column("Tarih (UTC)")
    table.add_column("Boyut", justify="right")
    table.add_column("Dosya", justify="right")
    table.add_column("Steam Cloud")
    table.add_column("Not")
    for s in snaps:
        marker = " [green](aktif)[/green]" if s.snapshot_id == latest_id else ""
        table.add_row(
            f"{s.snapshot_id}{marker}",
            s.created_at.strftime("%Y-%m-%d %H:%M:%S"),
            f"{s.size_bytes / 1024:.1f} KB",
            str(s.file_count),
            "Evet" if s.steam_cloud_synced else "Hayır",
            s.note,
        )
    console.print(table)


@saves_app.command("rollback")
def saves_rollback(
    snapshot_id: Annotated[str, typer.Argument(help="Geri dönülecek snapshot ID")],
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
) -> None:
    """Bir sonraki oyun açılışında yüklenecek save'i eski bir snapshot'a geri al."""
    cfg = _load(config)
    vault = SaveVault(cfg.saves.resolve_vault_dir(), max_snapshots=cfg.saves.max_snapshots)
    try:
        manifest = vault.rollback_to(snapshot_id)
    except Exception as exc:
        console.print(f"[bold red]Geri alma hatası:[/bold red] {exc}")
        raise typer.Exit(code=1)
    console.print(f"[green]Aktif save güncellendi:[/green] {manifest.snapshot_id} (SHA-256 doğrulandı)")


if __name__ == "__main__":
    app()
