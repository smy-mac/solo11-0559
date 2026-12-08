import argparse
import sqlite3
import sys
from pathlib import Path
from . import inputs
from .audit import audit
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
    dock = subs.add_parser('dock').add_subparsers(dest='operation', required=True)
    dock.add_parser('open').add_argument('--file', required=True, type=Path)
    dock.add_parser('step').add_argument('--file', required=True, type=Path)
    dock.add_parser('query').add_argument('--scene', required=True)
    for query in ('show', 'audit'):
        command = subs.add_parser(query)
        command.add_argument('--scene', required=True)
        command.add_argument('--tick', type=int)
    return root


def main(argv=None):
    args = parser().parse_args(argv)
    command = args.command
    try:
        value = inputs.parse(args.file.read_text(encoding='utf-8')) if hasattr(args, 'file') else None
        if hasattr(args, 'scene'):
            inputs.identifier(args.scene)
            if getattr(args, 'tick', None) is not None:
                inputs.integer(args.tick, 0, 256)
        read_only = command in ('show', 'audit') or (command == 'dock' and args.operation == 'query')
        with Store(args.db, read_only=read_only) as store:
            if command == 'init':
                result = store.init()
            elif command == 'demo':
                store.init()
                result = demo(store)
            elif command == 'seed':
                result = store.seed(value)
            elif command == 'show':
                result = store.show(args.scene, args.tick)
            elif command == 'audit':
                result = audit(store, args.scene, args.tick)
            elif command == 'dock':
                if args.operation == 'open':
                    result = store.open_dock(value)
                elif args.operation == 'step':
                    result = store.dock_step(value)
                else:
                    result = store.query_dock(args.scene)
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
