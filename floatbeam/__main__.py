import argparse
import json
import sqlite3
import sys
from pathlib import Path
from . import inputs, launch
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
    for query in ('show', 'audit'):
        command = subs.add_parser(query)
        command.add_argument('--scene', required=True)
        command.add_argument('--tick', type=int)
    line = subs.add_parser('line', help='核区间核验、标线签发与标线开场')
    line_ops = line.add_subparsers(dest='line_op', required=True)
    line_check = line_ops.add_parser('check', help='只核验申请并列出全部中心')
    line_check.add_argument('--file', required=True, type=Path)
    line_issue = line_ops.add_parser('issue', help='核验并签发标线入库')
    line_issue.add_argument('--file', required=True, type=Path)
    line_issue.add_argument('--policy', choices=launch.POLICIES, default='nearest_seed',
                            help='签发中心选择策略，默认 nearest_seed')
    line_open = line_ops.add_parser('open', help='按已签发标线选实际起点开场')
    line_open.add_argument('--line', required=True)
    line_open.add_argument('--x', required=True, help='闭区间内精确起点，如 1/2')
    line_open.add_argument('--file', type=Path, help='申请文件，提供时重新核对')
    line_open.add_argument('--scene-id')
    line_open.add_argument('--seed-event-id')
    line_show = line_ops.add_parser('show', help='查询已签发标线与核区间报告')
    line_show.add_argument('--line', required=True)
    line_ops.add_parser('list', help='列出本库已签发标线')
    return root


def main(argv=None):
    args = parser().parse_args(argv)
    command = args.command
    result = None
    try:
        if command == 'line':
            if args.line_op == 'check':
                result = launch.handle_line(None, args)
            else:
                with Store(args.db) as store:
                    result = launch.handle_line(store, args)
        else:
            value = inputs.parse(args.file.read_text(encoding='utf-8')) if getattr(args, 'file', None) else None
            if hasattr(args, 'scene'):
                inputs.identifier(args.scene)
                if args.tick is not None:
                    inputs.integer(args.tick, 0, 256)
            with Store(args.db, read_only=command in ('show', 'audit')) as store:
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
                else:
                    result = store.step(command, value)
        code = 5 if result.get('ok') is False else 0
    except inputs.Rejected as error:
        result = {'ok': False, 'reason': str(error)}
        if error.detail is not None:
            result['detail'] = error.detail
        code = 2
    except (ValueError, OSError, RecursionError) as error:
        result, code = {'ok': False, 'reason': 'INPUT_ERROR', 'detail': str(error)}, 2
    except sqlite3.Error as error:
        result, code = {'ok': False, 'reason': 'STORAGE_ERROR', 'detail': str(error)}, 4
    print(inputs.dump(result))
    return code


if __name__ == '__main__':
    sys.exit(main())
