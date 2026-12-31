"""Startup-only decision policy and explicit installation orchestration.

Only the frozen, interactive pre-engine launch path invokes installation.
Runtime discovery never invokes these functions.
"""
import os
from pathlib import Path
import sys

from xcstream.update_download import download_package


def interactive_update_allowed(*, frozen=None, stdin=None, stdout=None, args=(), env=None, container=None):
    frozen=getattr(sys,'frozen',False) if frozen is None else frozen
    stdin=sys.stdin if stdin is None else stdin;stdout=sys.stdout if stdout is None else stdout
    env=os.environ if env is None else env
    if not frozen or not stdin.isatty() or not stdout.isatty():return False
    if any(value in ('--headless','--setup','--generate-config','--help','-h') for value in args):return False
    if any(env.get(key) for key in ('INVOCATION_ID','JOURNAL_STREAM','NOTIFY_SOCKET','container',
                                   'KUBERNETES_SERVICE_HOST','XCSTREAM_UPDATE_CHILD')):return False
    if env.get('TERM')=='dumb':return False
    if env.get('XC_HEADLESS','').lower() in ('1','true','yes','on'):return False
    if container is None:
        container=Path('/.dockerenv').exists() or Path('/run/.containerenv').exists()
        if sys.platform.startswith('linux') and not container:
            try:
                groups=Path('/proc/1/cgroup').read_text()
                container=any(name in groups for name in ('docker','kubepods','containerd','lxc'))
            except OSError:pass
    return not container


def startup_choice(service, *, allowed, choose):
    """Default/current/Q never download or install, and headless never waits."""
    service.start()
    if not allowed:return 'current',None
    release=service.initial_result()
    if release is None:return 'current',None
    decision=choose(release)
    if decision not in ('current','update','quit'):raise ValueError('Invalid update decision')
    return decision,release if decision=='update' else None


def install_selected(service, selected, installation, *, instance_owned, cancel,
                     launch_and_check, download=download_package):
    """Hold ownership throughout prepare/activation/startup confirmation.

    The native adapter must keep its child behind a pre-engine startup barrier,
    stop/reap it on failure, and return only after the health handshake. A failed
    adapter must never return with a candidate that may start streaming later.
    """
    archive=None;prepared=False;confirmed=False;launch_context=None
    if not instance_owned:raise PermissionError('XCstream instance ownership required')
    with installation.exclusive():
        installation.recover()
        previous=installation.active()
        record=None
        try:
            fresh=service.refresh_selected(selected)
            archive=download(fresh,installation.root/'downloads',cancel=cancel)
            record,token=installation.prepare(archive,fresh,service.installed,
                                               instance_owned=instance_owned,cancel=cancel)
            prepared=True
            installation.activate(token)
            if cancel.is_set():raise InterruptedError('Update cancelled before launch')
            launch_context=launch_and_check(installation.executable(record),token)
            with launch_context as handoff:
                installation.confirm(token)
                handoff.allow_launch()
                confirmed=True
            return handoff
        finally:
            if archive is not None:Path(archive).unlink(missing_ok=True)
            if prepared and not confirmed:
                # The handoff context has stopped/reaped the child and regained
                # instance ownership before this rollback can run.
                if launch_context is not None and not getattr(launch_context,'safe_to_restore',False):
                    raise RuntimeError('Update child ownership is unresolved; startup stopped')
                if not installation.recover() and record is not None:
                    installation.restore_previous(record,previous)
