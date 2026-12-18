"""Command-line interface for Hirox."""

from __future__ import annotations

import json
import sys

import click
from rich.console import Console
from rich.table import Table

from hirox import __version__
from hirox.config import (
    get_config_path,
    get_value,
    init_config,
    load_config,
    save_config,
    set_value,
)
from hirox.config_tui import run_config_tui
from hirox.doctor import run_diagnostics
from hirox.runtime import HiroxRuntime
from hirox.security import compute_pairing_code
from hirox.tui import run_chat_tui

console = Console()


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(version=__version__, prog_name="hirox")
def main() -> None:
    """Hirox - Python-based multi-gateway AI agent."""


@main.command()
@click.option(
    "--gateway",
    "-g",
    "gateways",
    multiple=True,
    help="Specific gateway(s) to start (defaults to all enabled gateways).",
)
@click.option(
    "--port",
    type=int,
    default=None,
    help="Override runtime port.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Initialize runtime and gateways, print status, and exit immediately.",
)
def start(gateways: tuple[str, ...], port: int | None, dry_run: bool) -> None:
    """Start the Hirox agent runtime and gateways."""
    cfg = load_config()
    if port is not None:
        cfg.setdefault("runtime", {})["port"] = port

    runtime = HiroxRuntime(config=cfg)
    selected = list(gateways) if gateways else None

    if dry_run:
        statuses = runtime.registry.statuses()
        table = Table(title="Hirox Runtime (dry-run)")
        table.add_column("Gateway", style="cyan")
        table.add_column("Type")
        table.add_column("Status")
        for st in statuses:
            if st.enabled or (selected and st.name in selected):
                table.add_row(st.name, st.gateway_type, "ready (dry-run)")
        if not statuses:
            console.print("[yellow]No gateways enabled to start.[/yellow]")
        else:
            console.print(table)
        return

    rt_cfg = cfg.get("runtime", {})
    console.print(
        f"[bold cyan]Starting Hirox[/bold cyan] v{__version__} "
        f"on {rt_cfg.get('host', '127.0.0.1')}:{rt_cfg.get('port', 8765)}"
    )
    console.print("[dim]Press Ctrl+C to stop.[/dim]")
    runtime.run_forever(gateways=selected)
    console.print("[dim]Hirox stopped.[/dim]")


@main.command()
@click.option("--json", "as_json", is_flag=True, help="Output diagnostics as JSON.")
def doctor(as_json: bool) -> None:
    """Run environment, config, and gateway diagnostics."""
    results = run_diagnostics()
    has_fail = any(r.status == "fail" for r in results)

    if as_json:
        payload = [
            {"name": r.name, "status": r.status, "detail": r.detail}
            for r in results
        ]
        click.echo(json.dumps(payload, indent=2))
        if has_fail:
            sys.exit(1)
        return

    table = Table(title="Hirox Doctor")
    table.add_column("Check", style="cyan")
    table.add_column("Status")
    table.add_column("Detail")

    style_map = {
        "ok": "[green]OK[/green]",
        "warn": "[yellow]WARN[/yellow]",
        "fail": "[red]FAIL[/red]",
    }
    for r in results:
        table.add_row(r.name, style_map.get(r.status, r.status), r.detail)

    console.print(table)
    if has_fail:
        sys.exit(1)


@main.group("termux")
def termux_group() -> None:
    """Android/Termux integration (start at boot)."""


@termux_group.command("install-boot")
def termux_install_boot() -> None:
    """Start `hirox start` automatically after a phone reboot (needs the Termux:Boot app)."""
    from hirox.termux import install_boot_script, is_termux

    if not is_termux():
        raise click.ClickException("This command only works inside Termux.")
    console.print(f"[green]Boot script written:[/green] {install_boot_script()}")
    console.print(
        "Install the Termux:Boot app and open it once. For notifications install the Termux:API app "
        "and run `pkg install termux-api`. API keys must be saved via `hirox config` (not only exported)."
    )


@termux_group.command("remove-boot")
def termux_remove_boot() -> None:
    """Delete the boot script."""
    from hirox.termux import boot_script_path

    boot_script_path().unlink(missing_ok=True)
    console.print("[green]Boot script removed.[/green]")


@main.command()
@click.argument("challenge")
def pair(challenge: str) -> None:
    """Compute the 8-character verification code for a gateway pairing challenge."""
    code = compute_pairing_code(challenge)
    click.echo(code)


@main.group(invoke_without_command=True)
@click.pass_context
def config(ctx: click.Context) -> None:
    """Inspect and manage Hirox configuration (opens Config TUI by default)."""
    if ctx.invoked_subcommand is None:
        run_config_tui(console=console)


@config.command("tui")
def config_tui() -> None:
    """Launch the interactive Hirox Config TUI."""
    run_config_tui(console=console)


@config.command("path")
def config_path() -> None:
    """Print the active configuration file path."""
    click.echo(str(get_config_path()))


@config.command("init")
@click.option("--force", is_flag=True, help="Overwrite existing config file.")
def config_init(force: bool) -> None:
    """Create a default Hirox configuration file."""
    path, created = init_config(force=force)
    if created:
        console.print(f"[green]Initialized config:[/green] {path}")
    else:
        console.print(f"[yellow]Config already exists:[/yellow] {path}")


@config.command("show")
def config_show() -> None:
    """Display the effective Hirox configuration."""
    cfg = load_config()
    click.echo(json.dumps(cfg, indent=2, ensure_ascii=False))


@config.command("get")
@click.argument("key")
def config_get(key: str) -> None:
    """Get a configuration value by dotted key (e.g. runtime.port)."""
    try:
        val = get_value(key)
    except KeyError:
        console.print(f"[red]Key not found:[/red] {key}")
        sys.exit(1)
    if isinstance(val, (dict, list)):
        click.echo(json.dumps(val, indent=2, ensure_ascii=False))
    else:
        click.echo(str(val))


@config.command("set")
@click.argument("key")
@click.argument("value")
def config_set(key: str, value: str) -> None:
    """Set a configuration value by dotted key (e.g. runtime.port 9000)."""
    path, parsed = set_value(key, value)
    console.print(f"[green]Updated[/green] {key} = {parsed!r} ({path})")


@main.command()
@click.option("--gateway", "-g", default="cli", help="Gateway channel for chat.")
@click.option("--tui/--no-tui", default=True, help="Use interactive TUI mode.")
def chat(gateway: str, tui: bool) -> None:
    """Start an interactive chat session with Hirox."""
    if tui:
        run_chat_tui(gateway=gateway, console=console)
    else:
        console.print(f"[cyan]Hirox plain chat ({gateway})[/cyan] - Ctrl+C to exit")
        while True:
            try:
                line = input("you> ").strip()
            except (EOFError, KeyboardInterrupt):
                break
            if line in ("/exit", "/quit"):
                break
            if line:
                click.echo(f"hirox ({gateway})> {line}")


@main.group()
def schedule() -> None:
    """Manage scheduled (cron) agent tasks that deliver results to a gateway."""


@schedule.command("add")
@click.argument("cron")
@click.argument("prompt")
@click.option("--gateway", "-g", default="", help="Gateway to deliver the result (e.g. telegram). Empty = log only.")
@click.option("--target", "-t", default="", help="Chat/user id (defaults to the first paired sender).")
@click.option("--name", "-n", default="", help="Optional task name.")
def schedule_add(cron: str, prompt: str, gateway: str, target: str, name: str) -> None:
    """Add a task. CRON is 'min hour day month weekday' (local time) or @daily/@hourly/@weekly."""
    from hirox.scheduler import add_task

    try:
        task = add_task(cron, prompt, gateway=gateway, target=target, name=name)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    console.print(f"[green]Scheduled[/green] {task['id']}  {task['cron']} -> {task['gateway'] or 'log'}")
    console.print("[dim]Tasks run while `hirox start` is running.[/dim]")


@schedule.command("list")
def schedule_list() -> None:
    """List scheduled tasks."""
    from hirox.scheduler import load_tasks

    tasks = load_tasks()
    if not tasks:
        console.print("[dim]No scheduled tasks.[/dim]")
        return
    table = Table(title="Scheduled Tasks")
    for col in ("ID", "On", "Cron", "Gateway", "Name", "Last run", "Status"):
        table.add_column(col)
    for t in tasks:
        table.add_row(
            t["id"],
            "yes" if t.get("enabled", True) else "no",
            t["cron"],
            t.get("gateway") or "log",
            t.get("name", ""),
            t.get("last_run") or "-",
            t.get("last_status") or "-",
        )
    console.print(table)


@schedule.command("remove")
@click.argument("task_id")
def schedule_remove(task_id: str) -> None:
    """Remove a scheduled task."""
    from hirox.scheduler import remove_task

    if not remove_task(task_id):
        raise click.ClickException(f"No task with id '{task_id}'.")
    console.print(f"[green]Removed[/green] {task_id}")


@schedule.command("enable")
@click.argument("task_id")
def schedule_enable(task_id: str) -> None:
    """Enable a scheduled task."""
    from hirox.scheduler import set_task_enabled

    if not set_task_enabled(task_id, True):
        raise click.ClickException(f"No task with id '{task_id}'.")
    console.print(f"[green]Enabled[/green] {task_id}")


@schedule.command("disable")
@click.argument("task_id")
def schedule_disable(task_id: str) -> None:
    """Disable a scheduled task."""
    from hirox.scheduler import set_task_enabled

    if not set_task_enabled(task_id, False):
        raise click.ClickException(f"No task with id '{task_id}'.")
    console.print(f"[yellow]Disabled[/yellow] {task_id}")


@schedule.command("run")
@click.argument("task_id")
def schedule_run(task_id: str) -> None:
    """Run a task immediately (and deliver it to its gateway)."""
    from hirox.scheduler import load_tasks, run_task

    task = next((t for t in load_tasks() if t.get("id") == task_id), None)
    if task is None:
        raise click.ClickException(f"No task with id '{task_id}'.")
    rt = HiroxRuntime()
    click.echo(run_task(task, rt.run_scheduled_task))


@main.command("usage")
@click.option("--days", default=7, show_default=True, help="Number of days to show.")
@click.option("--json", "as_json", is_flag=True, help="Output JSON.")
def usage_cmd(days: int, as_json: bool) -> None:
    """Show token usage and cost per day and model, plus today's budget state."""
    from hirox.usage import check_budget, get_daily_totals, usage_report

    rows = usage_report(days)
    if as_json:
        click.echo(json.dumps({"rows": rows, "today": get_daily_totals()}, indent=2))
        return
    table = Table(title=f"Hirox Usage (last {days} days)")
    for col in ("Day", "Provider/Model", "Prompt", "Output", "Requests", "Cost (USD)"):
        table.add_column(col)
    for r in rows:
        table.add_row(
            r["day"],
            r["model"],
            f"{r['prompt_tokens']:,}",
            f"{r['completion_tokens']:,}",
            str(r["requests"]),
            f"{r['cost_usd']:.4f}" if r["cost_usd"] else "-",
        )
    console.print(table)
    state, msg = check_budget(load_config())
    if msg:
        console.print(f"[{'red' if state == 'block' else 'yellow'}]{msg}[/]")


@main.command("recall")
@click.argument("query")
@click.option("--limit", default=8, show_default=True)
@click.option("--reindex", is_flag=True, help="Rebuild the index from all saved sessions first.")
def recall_cmd(query: str, limit: int, reindex: bool) -> None:
    """Search past conversations (long-term memory)."""
    from hirox.recall import format_results, reindex_all, search

    if reindex:
        n = reindex_all()
        console.print(f"[dim]Indexed {n} messages.[/dim]")
    click.echo(format_results(search(query, limit)))


@main.group()
def mcp() -> None:
    """Inspect configured MCP (Model Context Protocol) servers."""


@mcp.command("list")
def mcp_list() -> None:
    """Start enabled MCP servers and list the tools they expose."""
    from hirox.mcp_client import get_manager

    cfg = load_config()
    if not cfg.get("mcp_servers"):
        console.print("[dim]No MCP servers configured. Add one under `mcp_servers` in config.json.[/dim]")
        return
    for st in get_manager().status(cfg):
        mark = "[green]running[/green]" if st["running"] else f"[red]down[/red] {st['error']}"
        console.print(f"[bold]{st['name']}[/bold] {mark}")
        for tname in st["tools"]:
            console.print(f"  - {tname}")


@main.group()
def skill() -> None:
    """Install and manage skills (folders with a SKILL.md)."""


@skill.command("install")
@click.argument("source")
@click.option("--force", is_flag=True, help="Replace an installed skill with the same name.")
def skill_install(source: str, force: bool) -> None:
    """Install from a local folder or git URL (append #subdir for a folder inside a repo)."""
    from hirox.skills import install_skill

    try:
        info = install_skill(source, force=force)
    except (ValueError, RuntimeError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc
    console.print(f"[green]Installed skill[/green] {info['name']}: {info['description']}")


@skill.command("list")
def skill_list() -> None:
    """List installed skills."""
    from hirox.skills import list_skills, skill_summary

    click.echo(skill_summary(list_skills()))


@skill.command("remove")
@click.argument("name")
def skill_remove(name: str) -> None:
    """Remove an installed skill."""
    from hirox.skills import remove_skill

    if not remove_skill(name):
        raise click.ClickException(f"Skill '{name}' is not installed.")
    console.print(f"[green]Removed skill[/green] {name}")


@main.group()
def roles() -> None:
    """Manage per-sender permission roles on gateways."""


@roles.command("list")
def roles_list() -> None:
    """List sender roles for every gateway."""
    cfg = load_config()
    found = False
    for gw_name, gw_cfg in (cfg.get("gateways") or {}).items():
        sender_roles = (gw_cfg or {}).get("sender_roles") or {}
        default = (gw_cfg or {}).get("permission_mode", "read_only")
        if not sender_roles:
            continue
        found = True
        console.print(f"[bold]{gw_name}[/bold] [dim](default: {default})[/dim]")
        for sender, role in sender_roles.items():
            console.print(f"  {sender}: {role}")
    if not found:
        console.print("[dim]No sender roles configured; gateway default permission_mode applies.[/dim]")


@roles.command("set")
@click.argument("gateway")
@click.argument("sender")
@click.argument("role", type=click.Choice(["read_only", "ask", "full_access"]))
def roles_set(gateway: str, sender: str, role: str) -> None:
    """Assign ROLE to SENDER on GATEWAY (e.g. `hirox roles set telegram 123456 full_access`)."""
    cfg = load_config()
    gws = cfg.setdefault("gateways", {})
    if gateway not in gws:
        raise click.ClickException(f"Unknown gateway '{gateway}'.")
    gws[gateway].setdefault("sender_roles", {})[sender] = role
    save_config(cfg)
    if role == "full_access" and gateway != "cli":
        console.print("[yellow]Warning: full_access lets this sender run commands and write files remotely.[/yellow]")
    console.print(f"[green]{gateway}:{sender} -> {role}[/green]")


@roles.command("remove")
@click.argument("gateway")
@click.argument("sender")
def roles_remove(gateway: str, sender: str) -> None:
    """Remove a sender's role (falls back to the gateway default)."""
    cfg = load_config()
    sender_roles = ((cfg.get("gateways") or {}).get(gateway) or {}).get("sender_roles") or {}
    if sender not in sender_roles:
        raise click.ClickException(f"No role for '{sender}' on '{gateway}'.")
    del sender_roles[sender]
    save_config(cfg)
    console.print(f"[green]Removed role for {gateway}:{sender}[/green]")
