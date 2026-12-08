import argparse
import json
import sqlite3
import sys
from pathlib import Path
from . import inputs
from .audit import audit, batch_audit
from .demo import demo
from .store import Store


class JsonParser(argparse.ArgumentParser):
    def error(self, message):
        print(inputs.dump({'ok': False, 'reason': 'ARGUMENT_ERROR', 'detail': message}))
        raise SystemExit(2)


def parser():
    root = JsonParser(description='浮梁回声离线磁浮试验台')
    root.add_argument('--db', required=True)
    subs = root.add_subparsers(dest='command', required=True)
    subs.add_parser('init', help='初始化版本化空库')
    subs.add_parser('demo', help='运行并审计内置夹具')
    subs.add_parser('seed').add_argument('--file', required=True, type=Path)
    for mode in inputs.MODES:
        subs.add_parser(mode).add_subparsers(dest='operation', required=True).add_parser(
            'step').add_argument('--file', required=True, type=Path)
    for query in ('show',):
        command = subs.add_parser(query)
        command.add_argument('--scene', required=True)
        command.add_argument('--tick', type=int)
    audit_command = subs.add_parser('audit')
    audit_command.add_argument('--scene', action='append',
                               help='one scene id for the ordinary audit; repeat it or give a '
                                    'comma-list to run one batch audit')
    audit_command.add_argument('--scenes', action='append',
                              help='comma-separated scene ids for one batch audit; may repeat')
    audit_command.add_argument('--tick', type=int, help='single --scene audit only')
    return root


def audit_scene_ids(args):
    ids = []
    for raw in getattr(args, 'scenes', None) or []:
        ids.extend(part.strip() for part in raw.split(',') if part.strip())
    for raw in getattr(args, 'scene', None) or []:
        ids.extend(part.strip() for part in raw.split(',') if part.strip())
    return ids


def main(argv=None):
    args = parser().parse_args(argv)
    command = args.command
    try:
        value = inputs.parse(args.file.read_text(encoding='utf-8')) if hasattr(args, 'file') else None
        with Store(args.db, read_only=command in ('show', 'audit')) as store:
            if command == 'init':
                result = store.init()
            elif command == 'demo':
                store.init()
                result = demo(store)
            elif command == 'seed':
                result = store.seed(value)
            elif command == 'show':
                inputs.identifier(args.scene)
                if args.tick is not None:
                    inputs.integer(args.tick, 0, 256)
                result = store.show(args.scene, args.tick)
            elif command == 'audit':
                scene_flags = getattr(args, 'scene', None) or []
                scene_ids = audit_scene_ids(args)
                plain_single = (not getattr(args, 'scenes', None) and len(scene_flags) == 1
                                and ',' not in scene_flags[0] and len(scene_ids) == 1)
                if plain_single:
                    # Legacy field-by-field audit: identical entry and output.
                    inputs.identifier(scene_ids[0])
                    if args.tick is not None:
                        inputs.integer(args.tick, 0, 256)
                    result = audit(store, scene_ids[0], args.tick)
                elif scene_ids:
                    if args.tick is not None:
                        raise inputs.Rejected('ARGUMENT_ERROR')
                    for scene_id in scene_ids:
                        inputs.identifier(scene_id)
                    result = batch_audit(store, scene_ids)
                else:
                    raise inputs.Rejected('ARGUMENT_ERROR')
            else:
                result = store.step(command, value)
        code = 5 if result.get('ok') is False else 0
    except inputs.Rejected as error:
        result, code = {'ok': False, 'reason': str(error)}, 2
    except (ValueError, OSError, RecursionError) as error:
        result, code = {'ok': False, 'reason': 'INPUT_ERROR', 'detail': str(error)}, 2
    except sqlite3.Error as error:
        result, code = {'ok': False, 'reason': 'STORAGE_ERROR', 'detail': str(error)}, 4
    print(inputs.dump(result))
    return code


if __name__ == '__main__':
    sys.exit(main())
