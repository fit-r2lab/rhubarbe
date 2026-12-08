#!/usr/bin/env python3

"""
Command-line entry point — all subcommands are click commands registered
on the top-level `cli` group.
"""

# pylint: disable=missing-function-docstring, logging-fstring-interpolation
# pylint: disable=redefined-outer-name, import-outside-toplevel, fixme

# DON'T import logger globally here
# we need to be able to mess inside the logger module
# before it gets loaded from another way

import os
import sys
import subprocess
import time
import logging
import asyncio
import traceback

import click
import requests

from asynciojobs import Scheduler, Job
from asyncssh.logging import set_log_level as asyncssh_set_log_level

from .config import Config
from .imagesrepo import ImagesRepo
from .selector import Selector, MisformedRange
from .action import Action
from .display import Display
from .display_curses import DisplayCurses
from .node import Node
from .imageloader import ImageLoader
from .imagesaver import ImageSaver
from .monitor.loop import MonitorLoop
from .monitor.nodes import MonitorNodes
from .monitor.phones import MonitorPhones
from .monitor.pdus import MonitorPdus
from .monitor.prometheus import PrometheusExporter
from .monitor.accountsmanager import AccountsManager
from .ssh import SshProxy
from .leases import Leases
from .book import Book
from .availability import Availability
from .inventorynodes import InventoryNodes
from .inventoryphones import InventoryPhones
from .inventorypdus import InventoryPdus
from .inventoryrelays import InventoryRelays

from .logger import monitor_logger


# ssh.py logs its debug messages in monitor_logger
# we want that off in interactive commands
def turn_off_ssh_debug_messages():
    class NoDebugFilter(logging.Filter):
        def filter(self, record):
            return record.levelno != logging.DEBUG
    monitor_logger.addFilter(NoDebugFilter())


RESERVATION_REQUIRED = ("This function requires a valid reservation - "
                        "or to be root or a privileged user")


####################
# exposed to the outside world (typically r2lab's nightly)

def check_reservation(leases, *,
                      root_allowed=True, verbose=False, login=None):
    """
    return a bool indicating if a login currently has a lease

    if login is None, the current login is used instead

    when True, root_allowed means that the root user is always granted access

    verbose can be
    None  : does not write anything
    False : write a message if lease is not there
    True : always write a message
    """

    async def check_leases():
        actual_login = login or leases.login
        if verbose:
            print(f"Checking current reservation for {actual_login} : ", end="")
        is_fine = await leases.booked_now_by(login=actual_login,
                                             root_allowed=root_allowed)
        if is_fine:
            if verbose:
                print("OK")
        else:
            if verbose is None:
                pass
            elif verbose:
                print(f"WARNING: Access currently denied to {actual_login}")
            else:
                print("access denied")
        return is_fine
    return asyncio.new_event_loop().run_until_complete(check_leases())


def no_reservation(leases):
    """
    returns True if nobody currently has a lease
    """
    async def check_leases():
        return not await leases.booked_now_by_anyone()
    return asyncio.new_event_loop().run_until_complete(check_leases())


####################
# shared selector handling (replaces add_selector_arguments / selected_selector)

_SELECTOR_RANGES_HELP = """\
nodes can be specified one by one, like: 1 004 fit01 reboot01;
or by range (inclusive) like: 2-12, fit4-reboot12;
or by range+step like 4-16-2 (all even numbers from 4 to 16);
ranges can also be excluded with '~', so ~1-4 means remove 1,2,3,4.

ex: 1-4 7-25-2 ~11-19-4  yields  1 2 3 4 7 9 13 17 21 23 25
"""

_ALL_NODES_HELP = (
    "add the contents of the testbed.all_scope config variable in the mix; "
    "can be combined with ranges, e.g. -a ~4-16-2")


def selector_options(f):
    """Decorator that adds -a/--all-nodes and a variadic RANGES argument."""
    f = click.argument('ranges', nargs=-1)(f)
    f = click.option('-a', '--all-nodes', is_flag=True, default=False,
                     help=_ALL_NODES_HELP)(f)
    return f


def build_selector(ranges, all_nodes, *, defaults_to_all=False):
    selector = Selector()
    if all_nodes:
        selector.use_all_scope()
    if not ranges and not all_nodes:
        if defaults_to_all:
            selector.use_all_scope()
        elif os.getenv('NODES'):
            for node in os.environ['NODES'].split():
                selector.add_range(node)
        else:
            raise click.UsageError(
                "no argument specified: "
                "this requires you to set env. variable 'NODES'")
    else:
        for one_range in ranges:
            selector.add_range(one_range)
    return selector


####################
# top-level group

CONTEXT_SETTINGS = {
    'help_option_names': ['-h', '--help'],
    'max_content_width': 100,
}


class AliasedGroup(click.Group):
    """A click.Group that accepts unambiguous prefixes of subcommand names,
    plus an optional dict of exact-name aliases.

    Exact (canonical or alias) matches always win; an ambiguous prefix errors
    with the candidates. Aliases are not surfaced in --help and don't take
    part in prefix matching.
    """

    def __init__(self, *args, aliases=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.aliases = aliases or {}

    def get_command(self, ctx, cmd_name):
        exact = super().get_command(ctx, cmd_name)
        if exact is not None:
            return exact
        if cmd_name in self.aliases:
            return super().get_command(ctx, self.aliases[cmd_name])
        matches = [name for name in self.list_commands(ctx)
                   if name.startswith(cmd_name)]
        if not matches:
            return None
        if len(matches) == 1:
            return super().get_command(ctx, matches[0])
        ctx.fail(f"Ambiguous command '{cmd_name}': "
                 f"matches {', '.join(sorted(matches))}")
        return None


@click.group(cls=AliasedGroup, context_settings=CONTEXT_SETTINGS)
def cli():
    """rhubarbe — manage the R2Lab testbed."""


####################


@cli.command()
@selector_options
def nodes(all_nodes, ranges):
    """Just display the hostnames of selected nodes."""
    selector = build_selector(ranges, all_nodes)
    print(" ".join(selector.node_names()))


####################
# CMC verbs

def cmc_verb(verb, resa_policy, *, timeout, selector):
    """
    resa_policy can be either
    (*) 'enforce': refuse to send the message if the lease is not there
    (*) 'warn': issue a warning when the lease is not there
    (*) 'none' - or anything else really: does not check the leases
    """
    message_bus = asyncio.Queue()
    leases = Leases(message_bus)

    if resa_policy in ('warn', 'enforce'):
        reserved = check_reservation(leases, verbose=False)
        if not reserved and resa_policy == 'enforce':
            return 1

    action = Action(verb, selector)
    return 0 if action.run(message_bus, timeout) else 1


def _timeout_option(config_key='cmc_default_timeout'):
    return click.option(
        '-t', '--timeout', type=float, show_default=True,
        default=Config().value('nodes', config_key),
        help="Specify global timeout for the whole process")


def _cmc_command(verb, resa_policy, help_text):
    """Build a click command for a CMC verb."""
    def callback(timeout, all_nodes, ranges):
        selector = build_selector(ranges, all_nodes)
        sys.exit(cmc_verb(verb, resa_policy, timeout=timeout, selector=selector))
    callback.__name__ = verb
    callback.__doc__ = help_text
    callback = selector_options(callback)
    callback = _timeout_option()(callback)
    return cli.command(name=verb)(callback)


_cmc_command('status', 'warn',
             "Send 'status' to the CMC interface of selected nodes.")
_cmc_command('on', 'enforce',
             "Send 'on' to the CMC interface of selected nodes. "
             + RESERVATION_REQUIRED)
_cmc_command('off', 'enforce',
             "Send 'off' to the CMC interface of selected nodes. "
             + RESERVATION_REQUIRED)
_cmc_command('reset', 'enforce',
             "Send 'reset' to the CMC interface of selected nodes. "
             + RESERVATION_REQUIRED)
_cmc_command('info', 'warn',
             "Send 'info' to the CMC interface of selected nodes.")
_cmc_command('usrpstatus', 'warn',
             "Send 'usrpstatus' to the CMC interface of selected nodes.")
_cmc_command('usrpon', 'enforce',
             "Send 'usrpon' to the CMC interface of selected nodes. "
             + RESERVATION_REQUIRED)
_cmc_command('usrpoff', 'enforce',
             "Send 'usrpoff' to the CMC interface of selected nodes. "
             + RESERVATION_REQUIRED)
_cmc_command('bothoff', 'enforce',
             "Send 'bothoff' to the CMC interface of selected nodes. "
             + RESERVATION_REQUIRED)


####################


@cli.command()
@click.option('-n', '--nodes', 'do_nodes', is_flag=True, default=False,
              help="Turn off nodes; implied by RANGES or -a. "
                   "With none of -n/-p/-u/-a/RANGES given, all three "
                   "subsystems are turned off (the historical behavior).")
@click.option('-p', '--phones', 'do_phones', is_flag=True, default=False,
              help="Turn off all phones.")
@click.option('-u', '--pdus', 'do_pdus', is_flag=True, default=False,
              help="Turn off all auto-off PDU devices.")
@_timeout_option('cmc_safe_timeout')
@selector_options
def bye(do_nodes, do_phones, do_pdus, timeout, all_nodes, ranges):
    """Turn off some or all of the testbed (nodes, phones, auto-off PDUs).

    With no scoping at all (no -n/-p/-u/-a and no RANGES), turns off
    everything: all nodes, all phones, all auto-off PDUs. As soon as any
    scoping is given, only the implied subsystems are turned off and the
    others are left alone; RANGES/-a only ever apply to nodes and imply -n.

    Allowed for anyone as long as nobody currently holds a reservation;
    once someone does, only that owner (or root/a privileged user) may
    run bye.
    """
    try:
        leases = Leases(asyncio.Queue())
        allowed = (check_reservation(leases, verbose=None)
                   or no_reservation(leases))
        if not allowed:
            print("bye: refusing - the testbed is currently reserved; "
                  "only the reservation owner (or root/admin) can run bye")
            sys.exit(1)

        explicit = do_nodes or do_phones or do_pdus or all_nodes or bool(ranges)
        if explicit:
            do_nodes = do_nodes or all_nodes or bool(ranges)
        else:
            do_nodes = do_phones = do_pdus = True

        if do_nodes:
            selector = build_selector(ranges, all_nodes, defaults_to_all=True)
            if selector.is_empty():
                selector.use_all_scope()

            message_bus = asyncio.Queue()
            print(f"{20*'='} bothoff {20*'='} (timeout={timeout})")
            Action('bothoff', selector).run(message_bus, timeout)

            # keep it simple for now
            time.sleep(1)

        if do_phones:
            print(f"{20*'='} phones {20*'='}")
            phones_ssh_timeout = float(Config().value('phones', 'ssh_timeout'))
            inventory_phones = InventoryPhones()
            for phone in inventory_phones.all_phones():
                command = [
                    "ssh", "-i", phone['gw_key'],
                    "-o", "StrictHostKeyChecking=no",
                    f"{phone['gw_user']}@{phone['gw_host']}", "phone-off"]
                print(" ".join(command))
                try:
                    subprocess.run(command, check=False,
                                   timeout=phones_ssh_timeout)
                except subprocess.TimeoutExpired:
                    print(f"phone-off timed out after "
                          f"{phones_ssh_timeout}s, moving on")

        if do_pdus:
            print(f"{20*'='} pdus {20*'='}")
            inventory_pdus = InventoryPdus.load()
            # sequential on purpose: ssh on the PDU unit looks fragile
            for device in inventory_pdus.devices:
                if device.auto_turn_off:
                    asyncio.run(device.off())
    except KeyboardInterrupt:
        print("bye: keyboard interrupt - exiting")
        sys.exit(1)


####################


def _check_known(nodes):
    """
    exit with a message if some of these nodes are not in the inventory
    (e.g. a slot with no node), as we cannot do anything with them
    """
    unknown = [node.cmc_name for node in nodes if not node.is_known()]
    if unknown:
        print("not in the inventory: " + " ".join(unknown))
        sys.exit(1)


def _check_frisbee_stacks(nodes):
    """
    exit if some of these nodes are unknown, or if their frisbee stack
    is missing from the pxelinux config directory
    """
    _check_known(nodes)
    errors = [error for error in (node.check_frisbee_stack()
                                  for node in nodes) if error]
    if errors:
        print("\n".join(errors))
        sys.exit(1)


def _rescue_list(selector):
    """
    print the frisbee symlinks found in pxelinux config_dir;
    if selector is not None, restrict to these nodes
    """
    root = Config().value('pxelinux', 'config_dir')
    inventory = InventoryNodes()
    wanted = None
    if selector is not None:
        message_bus = asyncio.Queue()
        wanted = {Node(cmc_name, message_bus).control_mac_address()
                  for cmc_name in selector.cmc_names()}
    found = 0
    for name in sorted(os.listdir(root)):
        path = os.path.join(root, name)
        # of the form 01-00-03-1d-0e-03-53
        if not (name.startswith('01-') and os.path.islink(path)):
            continue
        mac = name[3:].replace('-', ':')
        if wanted is not None and mac not in wanted:
            continue
        hostname = inventory.control_hostname_from_mac(mac) or "unknown"
        print(f"{hostname:<8} {name} -> {os.readlink(path)}")
        found += 1
    if not found:
        print("no rescue symlink found")


@cli.command()
@click.option('--reset', 'do_reset', is_flag=True, default=False,
              help="Undo a previous rescue: remove the frisbee pxelinux "
                   "symlinks of selected nodes, without rebooting them. "
                   "No reservation is required.")
@click.option('--list', 'do_list', is_flag=True, default=False,
              help="List the frisbee pxelinux symlinks currently in place; "
                   "RANGES and -a restrict the listing to these nodes.")
@_timeout_option()
@selector_options
def rescue(do_reset, do_list, timeout, all_nodes, ranges):
    """Reboot selected nodes on the frisbee image, and leave them there.

    \b
    Nothing is loaded: the nodes just come up in the frisbee image,
    where one can telnet to them and investigate (fdisk, dmesg, ...).
    Their next boot stays on the frisbee image until 'rhubarbe load'
    is run on them, or until 'rhubarbe rescue --reset' is used.
    This function requires a valid reservation
    - or to be root or a privileged user.
    """
    if do_reset and do_list:
        raise click.UsageError("--reset and --list are mutually exclusive")

    if do_list:
        selector = (build_selector(ranges, all_nodes)
                    if ranges or all_nodes else None)
        _rescue_list(selector)
        return

    selector = build_selector(ranges, all_nodes)
    message_bus = asyncio.Queue()

    if do_reset:
        nodes = [Node(cmc_name, message_bus)
                 for cmc_name in selector.cmc_names()]
        _check_known(nodes)
        for node in nodes:
            node.manage_nextboot_symlink('harddrive')
            print(f"{node.control_hostname()}: will boot off hard drive")
        return

    if not check_reservation(Leases(message_bus), verbose=False):
        sys.exit(1)

    nodes = [Node(cmc_name, message_bus)
             for cmc_name in selector.cmc_names()]
    _check_frisbee_stacks(nodes)
    # idle=0: we do not wait for the node to be up
    jobs = [Job(node.reboot_on_frisbee(0), critical=True) for node in nodes]
    display = Display(nodes, message_bus)
    scheduler = Scheduler(Job(display.run(), forever=True, critical=True),
                          *jobs, timeout=timeout, critical=False)
    try:
        if not scheduler.run():
            scheduler.debrief(silence_done_jobs=True)
            print(f"rhubarbe-rescue failed: {scheduler.why()}")
            sys.exit(1)
    except KeyboardInterrupt:
        print("rhubarbe-rescue : keyboard interrupt - exiting")
        sys.exit(1)
    finally:
        display.epilogue()
    # same delay that 'load' idles for after the reset
    idle = int(Config().value('nodes', 'idle_after_reset'))
    print(f"nodes are rebooting on the frisbee image; "
          f"allow about {idle}s before they are telnet-reachable")


####################


####################


@cli.command()
@click.option('-i', '--image', default=ImagesRepo().default(),
              show_default=True, help="Specify image to load")
@_timeout_option('load_default_timeout')
@click.option('-b', '--bandwidth', type=int, show_default=True,
              default=Config().value('networking', 'bandwidth'),
              help="Set bandwidth in Mibps for frisbee uploading")
@click.option('-c', '--curses', is_flag=True, default=False,
              help="Use curses to provide term-based animation")
@click.option('-n', '--no-reset', 'no_reset', is_flag=True, default=False,
              help="use this with nodes that are already running a frisbee "
                   "image; they won't get reset, neither before or after "
                   "the frisbee session")
@selector_options
def load(image, timeout, bandwidth, curses, no_reset, all_nodes, ranges):
    """Load an image on selected nodes in parallel.

    \b
    This function requires a valid reservation
    - or to be root or a privileged user.
    """
    reset = not no_reset
    Config().check_binaries()
    imagesrepo = ImagesRepo()

    message_bus = asyncio.Queue()
    selector = build_selector(ranges, all_nodes)
    if selector.is_empty():
        raise click.UsageError("no nodes selected")
    node_list = [Node(cmc_name, message_bus)
                 for cmc_name in selector.cmc_names()]
    _check_frisbee_stacks(node_list)

    message_bus.put_nowait({'selected_nodes': selector})
    from rhubarbe.logger import logger
    logger.info(f"timeout is {timeout}s")
    logger.info(f"bandwidth is {bandwidth} Mibps")

    actual_image = imagesrepo.locate_image(image, look_in_global=True)
    if not actual_image:
        print(f"Image file {image} not found - emergency exit")
        sys.exit(1)

    message_bus.put_nowait({'loading_image': actual_image})
    display_class = DisplayCurses if curses else Display
    display = display_class(node_list, message_bus)
    loader = ImageLoader(node_list, image=actual_image, bandwidth=bandwidth,
                         message_bus=message_bus, display=display)
    sys.exit(loader.main(reset=reset, timeout=timeout))


####################


@cli.command()
@click.option('-o', '--output', 'radical', required=True,
              help="Mandatory radical to name resulting image")
@_timeout_option('save_default_timeout')
@click.option('-c', '--comment', default=None,
              help="one-liner comment to insert in /etc/rhubarbe-image")
@click.option('-n', '--no-reset', 'no_reset', is_flag=True, default=False,
              help="use this with a node that is already running a frisbee "
                   "image; it won't get reset, neither before or after "
                   "the frisbee session")
@click.argument('node')
def save(radical, timeout, comment, no_reset, node):
    """Save an image from a node.

    The mandatory radical (-o) — together with nodename and date —
    is stored on the resulting image in /etc/rhubarbe-image.
    """
    reset = not no_reset
    Config().check_binaries()

    message_bus = asyncio.Queue()
    selector = Selector()
    selector.add_range(node)
    if len(selector) != 1:
        raise click.UsageError(f"could not resolve node '{node}'")
    cmc_name = next(selector.cmc_names())
    node_obj = Node(cmc_name, message_bus)
    _check_known([node_obj])
    nodename = node_obj.control_hostname()

    imagesrepo = ImagesRepo()
    actual_image = imagesrepo.where_to_save(nodename, radical)
    message_bus.put_nowait({'info': f"Saving image {actual_image}"})
    display = Display([node_obj], message_bus)
    saver = ImageSaver(node_obj, image=actual_image, radical=radical,
                       message_bus=message_bus, display=display,
                       comment=comment)
    sys.exit(saver.main(reset=reset, timeout=timeout))


####################


@cli.command()
@click.option('-c', '--curses', is_flag=True, default=False,
              help="Use curses to provide term-based animation")
@_timeout_option('wait_default_timeout')
@click.option('-b', '--backoff', type=float, show_default=True,
              default=Config().value('networking', 'ssh_backoff'),
              help="Specify backoff average between attempts to ssh connect")
@click.option('-u', '--user', default="root", show_default=True,
              help="select other username")
@click.option('-s', '--silent', is_flag=True, default=False,
              help="really don't write anything")
@click.option('-v', '--verbose', is_flag=True, default=False)
@selector_options
def wait(curses, timeout, backoff, user, silent, verbose, all_nodes, ranges):
    """Wait for selected nodes to be reachable by ssh.

    Returns 0 if all nodes indeed are reachable.
    """
    asyncssh_set_log_level(logging.WARNING)
    turn_off_ssh_debug_messages()

    if curses:
        verbose = True

    selector = build_selector(ranges, all_nodes)
    message_bus = asyncio.Queue()

    if verbose:
        message_bus.put_nowait({'selected_nodes': selector})
    from rhubarbe.logger import logger
    logger.info(f"wait: backoff is {backoff} and global timeout is {timeout}")

    node_list = [Node(cmc_name, message_bus)
                 for cmc_name in selector.cmc_names()]
    sshs = [SshProxy(node, username=user, verbose=verbose)
            for node in node_list]
    jobs = [Job(ssh.wait_for(backoff), critical=True) for ssh in sshs]

    display_class = DisplayCurses if curses else Display
    display = display_class(node_list, message_bus)

    scheduler = Scheduler(Job(display.run(), forever=True, critical=True),
                          *jobs, timeout=timeout, critical=False)
    rc = 0
    try:
        orchestration = scheduler.run()
        if not orchestration:
            if verbose:
                scheduler.debrief(silence_done_jobs=True)
            rc = 1
    except KeyboardInterrupt:
        print("rhubarbe-wait : keyboard interrupt - exiting")
        rc = 1
    finally:
        display.epilogue()
        if not silent:
            for ssh in sshs:
                print(f"{ssh.node}:ssh {'OK' if ssh.status else 'KO'}")
    sys.exit(rc)


####################


@cli.command()
@click.option('-l', '--labeled-only', 'labeled', is_flag=True, default=False,
              help="only images that have at least one symlink to them")
@click.option('-p', '--public-only', is_flag=True, default=False,
              help="display only publicly visible images")
@click.option('-S', '--size', 'sort_size', is_flag=True, default=False,
              help="sort by size (default is by name)")
@click.option('-D', '--date', 'sort_date', is_flag=True, default=False,
              help="sort by date")
@click.option('-r', '--reverse', is_flag=True, default=False,
              help="reverse sort")
@click.option('-n', '--narrow', is_flag=True, default=False,
              help="show only radicals instead of full paths")
@click.option('--and', 'and_or', flag_value='and', default='or',
              help="use AND logic instead of OR")
@click.option('-a', '--all', 'show_all', is_flag=True, default=False,
              help="also show the images stored in subfolders "
                   "of the images repo (by default only toplevel images "
                   "are shown, unless a search term is given)")
@click.option('-t', '--toplevel', is_flag=True, default=False,
              help="show only toplevel images, even when a search term "
                   "is given (which otherwise implies --all)")
@click.option('-s', '--subfolder', 'subfolders', multiple=True,
              help="show only the images stored in that subfolder of the "
                   "images repo (and below); can be repeated; "
                   "implies --all")
@click.argument('focus', nargs=-1)
def images(labeled, public_only, sort_size, sort_date, reverse,
           narrow, and_or, show_all, toplevel, subfolders, focus):
    """Display available images.

    By default only the images at the toplevel of the images repo are
    shown; but if you give a search term, the whole tree is searched,
    unless you use -t.
    """
    if toplevel and (show_all or subfolders):
        raise click.UsageError(
            "--toplevel cannot be used with --all or --subfolder")
    # someone who is looking for something wants to see it
    show_all = show_all or (bool(focus) and not toplevel)
    imagesrepo = ImagesRepo()
    if sort_size:
        sort_by = 'size'
    elif sort_date:
        sort_by = 'date'
    else:
        sort_by = 'name'
    sys.exit(imagesrepo.images(
        list(focus), sort_by, reverse, labeled, public_only, narrow, and_or,
        show_all, subfolders))


####################


@cli.command()
@click.option('-v', '--verbose', is_flag=True, default=False,
              help="show all files (i.e. with all symlinks)")
@click.argument('focus')
def resolve(verbose, focus):
    """For the input image, show what file would be used by `load`."""
    imagesrepo = ImagesRepo()
    sys.exit(imagesrepo.resolve(focus, verbose))


####################


@cli.command()
@click.option('-n', '--dry-run', default=None, is_flag=True,
              help="only show what would be done "
                   "(default unless running under sudo)")
def fix_links(dry_run):
    """Move dangling aliases next to the image they point to.

    When an image is moved to a subfolder of the images repo by hand,
    the aliases that lead to it stay behind and dangle. This looks for
    these in the whole repo, and moves each one into the folder where
    the image now sits, so it works again.

    \b
    Aliases that lead to another alias are only reported, as are the
    ambiguous cases (several candidate files, or name already taken).
    Needs sudo to actually do something.
    """
    imagesrepo = ImagesRepo()
    sys.exit(imagesrepo.fix_links(dry_run))


####################


@cli.command()
@click.option('-a', '--alias-name', 'aliases', multiple=True,
              help="also create a symlink of that name; can be repeated; "
                   "-a LINK points at the image, -a LINK:TARGET points at "
                   "TARGET, a name given by another -a or an existing one; "
                   "so ubuntu -> ubuntu-26 -> image is "
                   "-a ubuntu-26 -a ubuntu:ubuntu-26, in any order")
@click.option('-n', '--dry-run', default=None, is_flag=True,
              help="only show what would be done "
                   "(default unless running under sudo)")
@click.option('-f', '--force', is_flag=True, default=False,
              help="move files even if destination exists")
@click.option('-c', '--clean', is_flag=True, default=False,
              help="remove other matches than the one being promoted; "
                   "useful when one name has several matches and only "
                   "the last one is desired (typically after a successful rsave)")
@click.option('--subdir', default=None,
              help="store the image (and its alias) in that subfolder of the "
                   "images repo; default is the share_subdir config entry")
@click.argument('image')
def share(aliases, dry_run, force, clean, subdir, image):
    """Install privately-stored images into the global images repo.

    Destination name is derived from the radical provided at save-time
    (the trailing part after `saving__<date>__`).

    With -a it is possible to make the new image also visible under other
    names, possibly through a chain of aliases: -a ubuntu-26 -a
    ubuntu:ubuntu-26 makes ubuntu -> ubuntu-26 -> the image, whatever the
    order of the options. When only the inner alias changes, as in an
    incremental update, give just that one. If your account is enabled in /etc/sudoers.d/rhubarbe-share,
    the command will actually perform the mv operation — requires running
    via `sudo rhubarbe-share`.
    """
    imagesrepo = ImagesRepo()
    sys.exit(imagesrepo.share(image, aliases, dry_run, force, clean, subdir))


####################
# availability of nodes, kept in r2labapi


def availability_auth_options(f):
    f = click.option('-e', '--email',
                     help="Email for authentication.")(f)
    f = click.option('-p', '--password',
                     help="Password for authentication.")(f)
    return f


def _selected_ids(ranges, all_nodes):
    return sorted(build_selector(ranges, all_nodes).set)


@cli.group(cls=AliasedGroup, invoke_without_command=True)
@click.pass_context
def available(ctx):
    """Availability of nodes, as kept in r2labapi.

    \b
    Examples:
      rhubarbe available                 # status of all nodes, like list -a
      rhubarbe available list 1-5        # status of these nodes
      rhubarbe available no -r "dead fan" 12
      rhubarbe available yes 12
      rhubarbe available history -l 5 12

    Changing the availability requires a login/password for r2labapi
    (or use -e / -p, or the environment variables R2LABAPI_EMAIL
    and R2LABAPI_PASSWORD).
    """
    if ctx.invoked_subcommand is None:
        ctx.invoke(available_list, all_nodes=True, ranges=())


@available.command('yes')
@availability_auth_options
@selector_options
def available_yes(all_nodes, ranges, email, password):
    """Mark nodes as available."""
    ids = _selected_ids(ranges, all_nodes)
    sys.exit(Availability(email, password).set(ids, 'ok'))


@available.command('no')
@click.option('-r', '--reason', help="Why the nodes are not available; "
              "shown in the web interface, and kept in the history.")
@availability_auth_options
@selector_options
def available_no(all_nodes, ranges, reason, email, password):
    """Mark nodes as not available."""
    ids = _selected_ids(ranges, all_nodes)
    sys.exit(Availability(email, password).set(ids, 'ko', reason))


@available.command('list')
@selector_options
def available_list(all_nodes, ranges):
    """Show the status of nodes, and why when they are not available.

    Without nodes, shows all the nodes, like -a.
    """
    ids = sorted(build_selector(ranges, all_nodes,
                                defaults_to_all=True).set)
    sys.exit(Availability().show(ids))


@available.command('history')
@click.option('-l', '--limit', default=10, show_default=True,
              help="How many changes per node.")
@selector_options
def available_history(all_nodes, ranges, limit):
    """Show the latest changes of availability of nodes.

    Without nodes, shows all the nodes, like -a.
    """
    ids = sorted(build_selector(ranges, all_nodes,
                                defaults_to_all=True).set)
    sys.exit(Availability().history(ids, limit))


####################


TIME_HELP = "ISO timestamp, or keyword: now, today, tomorrow"


@cli.command()
@click.option('-c', '--check', is_flag=True,
              help="Check if you currently have a lease.")
@click.option('-a', '--after', default='now', show_default=True,
              help=f"Show leases ending after this time ({TIME_HELP}).")
@click.option('-b', '--before', default='tomorrow', show_default=True,
              help=f"Show leases starting before this time ({TIME_HELP}).")
@click.option('-u', '--upcoming', is_flag=True,
              help="Show all upcoming leases (ignore --before).")
@click.option('-n', '--no-admin', is_flag=True,
              help="Hide admin slices (r2lab-*).")
def leases(check, after, before, upcoming, no_admin):
    """Display leases; by default shows from now until midnight."""
    message_bus = asyncio.Queue()
    the_leases = Leases(message_bus)
    if check:
        access = check_reservation(the_leases, verbose=True)
        sys.exit(0 if access else 1)
    the_leases.after_filter = Leases.resolve_time_keyword(after)
    if upcoming:
        the_leases.before_filter = None
    else:
        the_leases.before_filter = Leases.resolve_time_keyword(before)
    the_leases.no_admin = no_admin
    loop = asyncio.new_event_loop()
    loop.run_until_complete(the_leases.main())
    loop.close()


####################


@cli.command()
@click.argument('start')
@click.argument('end')
@click.option('-q', '--query', is_flag=True,
              help="Don't book, just check if the slot is free.")
@click.option('-d', '--delete', is_flag=True,
              help="Delete the lease for the given time slot.")
@click.option('-s', '--slice', 'slice_name',
              help="Slice name (mandatory unless using -q or -d).")
@click.option('-e', '--email', help="Email for authentication.")
@click.option('-p', '--password', help="Password for authentication.")
@click.option('-v', '--verbose', is_flag=True, help="Be verbose.")
def book(start, end, query, delete, slice_name, email, password, verbose):
    """Book, query, or delete a lease on the testbed.

    START and END are time specs: 2020-01-01T00:00, "2020-01-01 00:00",
    or 14:00 (meaning today).
    """
    book_obj = Book(email=email, password=password, verbose=verbose)
    start_epoch = book_obj.canonical_date(start)
    end_epoch = book_obj.canonical_date(end)
    try:
        if query:
            ok = book_obj.query(start_epoch, end_epoch)
        elif delete:
            ok = book_obj.delete(start_epoch, end_epoch)
        else:
            if slice_name is None:
                raise click.UsageError(
                    "--slice is mandatory unless using -q or -d")
            ok = book_obj.book(slice_name, start_epoch, end_epoch)
    except requests.exceptions.RequestException as exc:
        if hasattr(exc, 'response') and exc.response is not None:
            print(f"HTTP error ({exc.response.status_code}): {exc}")
        else:
            print(f"Could not reach the r2lab API: {exc}")
        ok = False
    sys.exit(0 if ok else 1)


####################
# monitors

from rhubarbe.logger import r2lab_sidecar_logger  # noqa: E402


def set_loggers_level(verbose, debug):
    print("setting logger level on r2lab-sidecar and monitor")
    if debug:
        monitor_logger.setLevel(logging.DEBUG)
        r2lab_sidecar_logger.setLevel('DEBUG')
    elif verbose:
        monitor_logger.setLevel('INFO')
        r2lab_sidecar_logger.setLevel('INFO')
    else:
        monitor_logger.setLevel('WARNING')
        r2lab_sidecar_logger.setLevel('WARNING')


def _monitor_common_options(cycle_key, prometheus_key):
    """Decorator stack shared by monitor commands."""
    def decorator(f):
        f = click.option(
            '--prometheus-port', type=int, show_default=True,
            default=Config().value('monitor', prometheus_key),
            help="port for Prometheus /metrics endpoint (0 to disable)")(f)
        f = click.option('-d', '--debug', is_flag=True, default=False)(f)
        f = click.option('-v', '--verbose', is_flag=True, default=False)(f)
        f = click.option(
            '-u', '--sidecar-url', show_default=True,
            default=Config().value('sidecar', 'url'),
            help="url for the sidecar server")(f)
        f = click.option(
            '-c', '--cycle', type=float, show_default=True,
            default=Config().value('monitor', cycle_key),
            help="Delay to wait between 2 probes")(f)
        return f
    return decorator


def _watchdog_options(f):
    """Options for the stall watchdog of monitornodes and monitorphones."""
    f = click.option(
        '--stall-check-period', type=float, show_default=True, default=30.,
        help="how often the watchdog checks for a stall (seconds)")(f)
    f = click.option(
        '--stall-timeout', type=float, show_default=True, default=300.,
        help="exit if nothing could be sent to the sidecar for that long "
             "(seconds); systemd then restarts the service")(f)
    return f


@cli.command()
@_monitor_common_options('cycle_nodes', 'prometheus_port_nodes')
@_watchdog_options
@selector_options
def monitornodes(cycle, sidecar_url, verbose, debug, prometheus_port,
                 stall_timeout, stall_check_period,
                 all_nodes, ranges):
    """Cyclically probe all selected nodes; report status to the sidecar."""
    set_loggers_level(verbose, debug)
    PrometheusExporter().start(prometheus_port)

    selector = build_selector(ranges, all_nodes)
    message_bus = asyncio.Queue()
    display = Display([], message_bus)

    monitor_logger.info({'selected_nodes': selector})
    mon = MonitorNodes(selector.cmc_names(),
                       message_bus=message_bus,
                       cycle=cycle,
                       sidecar_url=sidecar_url,
                       verbose=verbose,
                       stall_timeout=stall_timeout,
                       stall_check_period=stall_check_period)

    async def async_main():
        await asyncio.gather(mon.run_forever(), display.run())

    MonitorLoop("monitornodes").run(async_main())


@cli.command()
@_monitor_common_options('cycle_phones', 'prometheus_port_phones')
@_watchdog_options
def monitorphones(cycle, sidecar_url, verbose, debug, prometheus_port,
                  stall_timeout, stall_check_period):
    """Cyclically probe all known phones; report status to the sidecar."""
    set_loggers_level(verbose, debug)
    PrometheusExporter().start(prometheus_port)

    monitor_logger.info("Using all phones")
    mon = MonitorPhones(cycle=cycle, sidecar_url=sidecar_url, verbose=verbose,
                        stall_timeout=stall_timeout,
                        stall_check_period=stall_check_period)
    MonitorLoop("monitorphones").run(mon.run_forever())


@cli.command()
@_monitor_common_options('cycle_pdus', 'prometheus_port_pdus')
@click.argument('names', nargs=-1)
def monitorpdus(cycle, sidecar_url, verbose, debug, prometheus_port, names):
    """Cyclically probe all known PDUs; report status to the sidecar."""
    set_loggers_level(verbose, debug)
    PrometheusExporter().start(prometheus_port)

    monitor_logger.info(f"Monitoring pdus: {list(names) or 'all'}")
    mon = MonitorPdus(cycle=cycle, sidecar_url=sidecar_url,
                      verbose=verbose, names=list(names))
    MonitorLoop("monitorpdus").run(mon.run_forever())


####################


@cli.command()
@click.option('-c', '--cycle', default=None,
              help="Set cycle in seconds; 0 means run only once; "
                   "default from config file.")
@click.option('-d', '--debug', is_flag=True, default=False)
def accountsmanager(cycle, debug):
    """The core of the accounts manager; reserved to root."""
    sys.exit(AccountsManager().main(cycle, debug))


####################


@cli.command()
def inventory():
    """Display inventory."""
    InventoryNodes().display(verbose=True)


####################


@cli.command()
@click.argument('sections', nargs=-1)
def config(sections):
    """Display global configuration."""
    Config().display(list(sections))


####################


####################
# pdu — click subgroup


@cli.group(cls=AliasedGroup)
@click.option('-v', '--verbose', is_flag=True, default=False)
@click.pass_context
def pdu(ctx, verbose):
    """Manage PDUs (power distribution units).

    \b
    Examples:
      rhubarbe pdu list               # static listing of known PDUs/devices
      rhubarbe pdu list r2lab         # list one pdu_host (static info)
      rhubarbe pdu list jaguar        # works with device names too
      rhubarbe pdu status r2lab       # probe pdu_host live
      rhubarbe pdu status jaguar      # probe device live
      rhubarbe pdu on jaguar
      rhubarbe pdu off panther
      rhubarbe pdu reset n300

    For off/reset, a soft shutdown (`shutdown -h now` over ssh) is
    attempted first when the device is configured for it.
    """
    if verbose:
        import rhubarbe.inventorypdus
        rhubarbe.inventorypdus.VERBOSE = True
    ctx.obj = InventoryPdus.load()


@pdu.command('list')
@click.argument('names', nargs=-1)
@click.pass_obj
def pdu_list(inv, names):
    """List known PDUs and devices (static info, no probe)."""
    inv.display_list(list(names))


@pdu.command('status')
@click.argument('names', nargs=-1)
@click.pass_obj
def pdu_status(inv, names):
    """Probe PDUs and/or devices for their current status."""
    if not names:
        inv.status()
        return
    for name in names:
        try:
            pdu_host = inv.get_pdu_host(name)
            asyncio.run(pdu_host.probe())
            continue
        except ValueError:
            pass
        try:
            device = inv.get_device(name)
            asyncio.run(device.run_action('status'))
        except ValueError:
            print(f"unknown device {name}")


def _pdu_device_action(inv, command, name):
    # like the CMC on/off/reset verbs, this requires a valid lease
    leases = Leases(asyncio.Queue())
    if not check_reservation(leases, verbose=False):
        sys.exit(1)
    try:
        device = inv.get_device(name)
        sys.exit(asyncio.run(device.run_action(command)))
    except ValueError as exc:
        print(exc)
        sys.exit(255)


@pdu.command('on')
@click.argument('name')
@click.pass_obj
def pdu_on(inv, name):
    """Turn on a device."""
    _pdu_device_action(inv, 'on', name)


@pdu.command('off')
@click.argument('name')
@click.pass_obj
def pdu_off(inv, name):
    """Turn off a device (soft shutdown first if configured)."""
    _pdu_device_action(inv, 'off', name)


@pdu.command('reset')
@click.argument('name')
@click.pass_obj
def pdu_reset(inv, name):
    """Reset a device (soft shutdown first if configured)."""
    _pdu_device_action(inv, 'reset', name)


####################
# relay — click subgroup


@cli.group(cls=AliasedGroup,
           aliases={'print-temperatures': 'print',
                    'store-temperatures': 'store'})
def relay():
    """Perform temperature acquisition on the known relays.

    `print-temperatures` and `store-temperatures` are accepted as aliases
    for `print` and `store` respectively.
    """


@relay.command('print')
def relay_print_cmd():
    """Print current temperatures on stdout."""
    InventoryRelays.load().get_temperatures(mode='print')


@relay.command('store')
def relay_store_cmd():
    """Store current temperatures in the database."""
    InventoryRelays.load().get_temperatures(mode='store')


####################


@cli.command()
def relaysapi():
    """Run the relay API service."""
    from rhubarbe.api.relays import run_relays_api_service
    run_relays_api_service()


####################


@cli.command()
def version():
    """Print the rhubarbe version."""
    from rhubarbe.version import __version__
    print(f"rhubarbe version {__version__}")


####################


@cli.command()
@click.argument('subcommand', nargs=-1)
@click.pass_context
def help(ctx, subcommand):  # pylint: disable=redefined-builtin
    """Show help for rhubarbe or a specific subcommand."""
    root = ctx.parent  # context of the `cli` group
    if not subcommand:
        click.echo(cli.get_help(root))
        return
    cmd = cli
    sub_ctx = root
    for name in subcommand:
        if not isinstance(cmd, click.Group):
            raise click.UsageError(f"'{name}' is not a subcommand group")
        next_cmd = cmd.get_command(sub_ctx, name)
        if next_cmd is None:
            raise click.UsageError(f"no such command: {' '.join(subcommand)}")
        sub_ctx = click.Context(next_cmd, info_name=name, parent=sub_ctx)
        cmd = next_cmd
    click.echo(cmd.get_help(sub_ctx))


####################
# docker — click subgroup


@cli.group(cls=AliasedGroup)
def docker():
    """Run user containers on nodes loaded with a docker-enabled image.

    \b
    Conventions:
      - the nodes boot a frisbee 'host image' that has docker installed
        (docker, or podman on fedora; the remote command is always 'docker')
      - the user container is always named 'container'; it owns ssh port 22
        and the host's own sshd listens on [docker] host_ssh_port
      - container images live in the [docker] registry
    """


def _docker_ssh_settings():
    config = Config()
    return (int(config.value('docker', 'host_ssh_port')),
            float(config.value('networking', 'ssh_backoff')),
            config.value('docker', 'registry'))


def _run_docker_jobs(jobs, timeout):
    """run jobs in a scheduler, return the list of their results (bool)"""
    asyncssh_set_log_level(logging.WARNING)
    turn_off_ssh_debug_messages()

    # ssh.py also logs one INFO line per command run, too noisy here
    class NoInfoFilter(logging.Filter):
        def filter(self, record):
            return record.levelno >= logging.WARNING
    monitor_logger.addFilter(NoInfoFilter())
    scheduler = Scheduler(*jobs, timeout=timeout, critical=False)
    try:
        scheduler.run()
    except KeyboardInterrupt:
        print("rhubarbe docker : keyboard interrupt - exiting")
        return [False for _ in jobs]
    return [job.result() is True for job in jobs]


@docker.command('load')
@click.option('--host-image', default=None,
              help="frisbee image to load on the nodes "
                   "(default: [docker] host_image, i.e. 'docker'; "
                   "use 'podman' for the fedora flavour)")
@click.option('-k', '--keep-host', 'keep_host', is_flag=True, default=False,
              help="keep the host image as it is: no reboot, no frisbee; "
                   "the nodes must already run a docker-capable image "
                   "(with the host sshd on the [docker] host_ssh_port)")
@click.option('-i', '--image', 'container_image', default=None,
              help="container image to run: a short name like 'ubuntu' is "
                   "looked for in r2lab/SLICE/, then in r2lab/, then on "
                   "Docker Hub; docker.io/library/ubuntu, quay.io/org/img "
                   "are used as is "
                   "(default: [docker] default_container_image)")
@_timeout_option('docker_default_timeout')
@click.option('-b', '--bandwidth', type=int, show_default=True,
              default=Config().value('networking', 'bandwidth'),
              help="Set bandwidth in Mibps for frisbee uploading")
@click.option('--wait', 'wait_container', is_flag=True, default=False,
              help="wait until the container's ssh (port 22) is reachable")
@selector_options
def docker_load(host_image, keep_host, container_image, timeout, bandwidth,
                wait_container, all_nodes, ranges):
    """Load the docker host image, then pull and run a container.

    \b
    This function requires a valid reservation
    - or to be root or a privileged user.
    """
    from rhubarbe.dockercmd import deploy, say, start_clock
    start_time = start_clock()
    config = Config()
    config.check_binaries()
    host_port, backoff, _ = _docker_ssh_settings()
    host_image_given = host_image is not None
    if host_image is None:
        host_image = config.value('docker', 'host_image')
    if container_image is None:
        try:
            container_image = config.value('docker', 'default_container_image')
        except Exception:                               # pylint: disable=w0703
            raise click.UsageError(
                "no container image: use -i or set "
                "default_container_image in the [docker] section") from None

    selector = build_selector(ranges, all_nodes)
    if selector.is_empty():
        raise click.UsageError("no nodes selected")

    # find out what is going to be pulled, and that it exists, before
    # spending minutes on the host image
    from rhubarbe.dockercmd import load_reference
    container_image, status = load_reference(container_image)
    if status == 'missing':
        say(f"{container_image}: no such image, or not accessible - "
            f"nothing was done")
        sys.exit(1)
    if status == 'unknown':
        say(f"{container_image}: could not check that it exists, going on")

    if keep_host and host_image_given:
        raise click.UsageError("--keep-host and --host-image are exclusive")
    if not keep_host:
        actual_image = ImagesRepo().locate_image(host_image, look_in_global=True)
        if not actual_image:
            print(f"Host image {host_image} not found - emergency exit")
            sys.exit(1)

        # phase 1 : frisbee load of the host image
        message_bus = asyncio.Queue()
        node_list = [Node(cmc_name, message_bus)
                     for cmc_name in selector.cmc_names()]
        _check_frisbee_stacks(node_list)
        message_bus.put_nowait({'selected_nodes': selector})
        message_bus.put_nowait({'loading_image': actual_image})
        # same origin for the +NNNs counters as in phase 2
        display = Display(node_list, message_bus, start_time=start_time)
        loader = ImageLoader(node_list, image=actual_image, bandwidth=bandwidth,
                             message_bus=message_bus, display=display)
        retcod = loader.main(reset=True, timeout=timeout)
        if retcod != 0:
            print(f"host image load failed, not running {container_image}")
            sys.exit(retcod)

    # phase 2 : run the container through the host's sshd
    say(f"running container image {container_image}")
    message_bus = asyncio.Queue()
    node_list = [Node(cmc_name, message_bus)
                 for cmc_name in selector.cmc_names()]
    jobs = [Job(deploy(node, container_image, host_port=host_port,
                       backoff=backoff, wait_container=wait_container))
            for node in node_list]
    results = _run_docker_jobs(jobs, timeout)
    for node, ok in zip(node_list, results):
        if not ok:
            say(f"{node.control_hostname()}: docker load KO")
    sys.exit(0 if all(results) else 1)


@docker.command('images')
@click.option('-a', '--all', 'show_all', is_flag=True, default=False,
              help="also show the images outside our namespace "
                   "(r2lab/)")
@click.option('-m', '--mirror', 'mirror', is_flag=True, default=False,
              help="list what the [docker] mirror (the pull-through cache of "
                   "Docker Hub) holds instead: the images that are already "
                   "cached and so fast to pull")
@click.argument('patterns', nargs=-1)
def docker_images(show_all, mirror, patterns):
    """List the images in the private registry.

    Shows registry/name:tag, ready to be used with -i; only the names that
    contain one of the PATTERNS, if any are given. By default only our own
    namespace is shown, r2lab/.

    With --mirror, shows the images held by the mirror instead, as
    name:tag (ubuntu:latest, jupyter/base-notebook:latest).
    """
    from rhubarbe.dockercmd import list_images, list_mirror_images
    import requests
    try:
        if mirror:
            images = list_mirror_images(patterns)
            if images is None:
                print("no [docker] mirror is configured", file=sys.stderr)
                sys.exit(1)
        else:
            images = list_images(patterns, show_all)
    except requests.RequestException as exc:
        print(f"cannot probe the {'mirror' if mirror else 'registry'}: {exc}")
        sys.exit(1)
    for image in images:
        print(image)
    if not images:
        print("no matching image", file=sys.stderr)


@docker.command('rmi')
@click.option('-y', '--yes', is_flag=True, default=False,
              help="do not ask for confirmation")
@click.option('-a', '--all-tags', is_flag=True, default=False,
              help="delete the image with all the tags that point to it")
@click.argument('images', nargs=-1, required=True)
def docker_rmi(yes, all_tags, images):
    """Delete images from the private registry; reserved to root.

    Only our own namespace (r2lab/) is accepted. A name without
    it is looked for like with 'load -i': first among root's own images
    (r2lab-admin/), then right under r2lab/, e.g. SLICE/NAME.
    :latest is added if missing. If the image has other tags, only the one
    named is removed, unless --all-tags; if the registry cannot do that,
    nothing is deleted. This does not free any disk space: that takes the
    garbage collection of the registry.
    """
    from rhubarbe.dockercmd import (
        rmi_candidates, manifest_digest, other_tags, delete_manifest)
    import requests
    if os.geteuid() != 0:
        raise click.UsageError("rmi is reserved to root")
    status = 0
    for image in images:
        try:
            for repository, tag in rmi_candidates(image):
                digest = manifest_digest(repository, tag)
                if digest is not None:
                    break
        except (ValueError, requests.RequestException) as exc:
            print(f"{image}: {exc}")
            status = 1
            continue
        if digest is None:
            print(f"{repository}:{tag}: no such image")
            status = 1
            continue
        try:
            others = other_tags(repository, tag, digest)
        except requests.RequestException as exc:
            print(f"{repository}:{tag}: {exc}")
            status = 1
            continue
        untag = bool(others) and not all_tags
        also = ", ".join(others)
        if untag:
            question = (f"remove tag {repository}:{tag} ? "
                        f"(the image stays, as {also})")
        elif others:
            question = (f"delete {repository}:{tag} AND its other tags "
                        f"{also} ?")
        else:
            question = f"delete {repository}:{tag} ({digest[:19]}...)?"
        if not yes and not click.confirm(question):
            continue
        try:
            error = delete_manifest(repository, tag if untag else digest)
        except requests.RequestException as exc:
            error = str(exc)
        if error:
            print(f"{repository}:{tag}: {error}")
            if untag:
                print(f"nothing was deleted; the image is also tagged {also}, "
                      f"use --all-tags to delete it altogether")
            status = 1
        elif untag:
            print(f"{repository}:{tag}: tag removed, image kept as {also}")
        else:
            print(f"{repository}:{tag}: deleted")
    sys.exit(status)


@docker.command('url')
@click.argument('path', default="")
def docker_url(path):
    """Print the URL of the registry API, for crafting requests.

    \b
    Examples:
      curl $(rhubarbe docker url)/_catalog
      curl $(rhubarbe docker url r2lab/r2lab-admin/ubuntu/tags/list)
    """
    from rhubarbe.dockercmd import registry_api_url
    print(registry_api_url(path))


@docker.command('save')
@click.option('-o', '--output', 'images', required=True, multiple=True,
              help="NAME[:TAG] to commit and push the image as; it goes in "
                   "your slice's space, i.e. registry/r2lab/SLICE/NAME; "
                   "repeat to give several names to the same image")
@click.option('-y', '--yes', is_flag=True, default=False,
              help="overwrite an existing image without asking")
@_timeout_option('docker_default_timeout')
@click.argument('node')
def docker_save(images, yes, timeout, node):
    """Commit the container on a node and push it to the registry.

    \b
    'save -o foo' pushes [docker] registry/r2lab/SLICE/foo, where SLICE is
    your login (r2lab-admin for root); a name that starts with r2lab/
    is taken as a full path, e.g. r2lab/foo.

    \b
    Without a tag, :latest is meant. To keep a dated version and have it
    be the latest as well:
      rhubarbe docker save 12 -o foo:2026-12-08 -o foo

    Asks for confirmation if any of these images already exists, unless -y.
    """
    import requests
    from rhubarbe.dockercmd import commit_and_push, save_reference, \
        say, start_clock, repository_and_tag, manifest_digest
    host_port, _, _ = _docker_ssh_settings()
    images = list(dict.fromkeys(save_reference(image) for image in images))
    existing = []
    for image in images:
        try:
            if manifest_digest(*repository_and_tag(image)):
                existing.append(image)
        except ValueError:
            pass                    # another registry: not ours to check
        except requests.RequestException as exc:
            print(f"could not check whether {image} exists ({exc}), going on")
    if existing and not yes:
        if not click.confirm(f"already there: {', '.join(existing)} - "
                             f"overwrite?"):
            print("nothing was done")
            sys.exit(1)
    start_clock()

    selector = Selector()
    selector.add_range(node)
    if len(selector) != 1:
        raise click.UsageError(f"could not resolve node '{node}'")
    node_obj = Node(next(selector.cmc_names()), asyncio.Queue())
    _check_known([node_obj])
    results = _run_docker_jobs(
        [Job(commit_and_push(node_obj, images, host_port=host_port))], timeout)
    if not results[0]:
        say(f"{node_obj.control_hostname()}: docker save KO")
    sys.exit(0 if results[0] else 1)


####################
# entry point


def _translate_dashed_invocation():
    """Translate `rhubarbe-<sub> ...` into `rhubarbe <sub> ...`.

    Looked up against the click registry so it works for both leaf commands
    and subgroups (e.g. `rhubarbe-pdu list jaguar`).
    """
    basename = os.path.basename(sys.argv[0])
    if not basename.startswith('rhubarbe-'):
        return
    sub = basename[len('rhubarbe-'):]
    if sub in cli.commands:
        sys.argv = [sys.argv[0], sub] + sys.argv[1:]


def main():
    """Single entry point for all `rhubarbe*` console scripts."""
    sys.stdout = os.fdopen(sys.stdout.fileno(), 'w', 1)
    sys.stderr = os.fdopen(sys.stderr.fileno(), 'w', 1)
    _translate_dashed_invocation()
    try:
        cli(prog_name='rhubarbe')
    except MisformedRange as exc:
        print("ERROR:", exc)
        sys.exit(1)
    except SystemExit:
        raise
    except Exception as exc:  # pylint: disable=broad-except
        traceback.print_exc()
        print(f"rhubarbe: Something went badly wrong: {exc}")
        sys.exit(1)
