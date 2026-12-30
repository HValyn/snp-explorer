"""
Manage the app's accounts. Run from anywhere:

  python manage_users.py add NAME            create an account (asks for the password)
  python manage_users.py passwd NAME         set a new password; logs them out everywhere
  python manage_users.py disable NAME        block an account and log it out
  python manage_users.py enable NAME
  python manage_users.py list
  python manage_users.py assign-jobs NAME    give NAME the batch jobs that have no owner
                                             (those made before accounts existed)

Changes apply at once; the backend doesn't need a restart.
"""
import argparse
import getpass
import os
import sys
import time
from pathlib import Path

import auth


def ask_password() -> str:
    password = getpass.getpass('Password: ')
    if getpass.getpass('Repeat password: ') != password:
        raise auth.AuthError('The passwords did not match.')
    return password


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    for name in ('add', 'passwd', 'disable', 'enable', 'assign-jobs'):
        sub.add_parser(name).add_argument('username')
    sub.add_parser('list')
    args = parser.parse_args(argv)

    auth.init_users_db()
    try:
        if args.command == 'list':
            for u in auth.list_users():
                created = time.strftime('%Y-%m-%d', time.localtime(u['created_at']))
                print(f"{u['username']:<32} created {created}{'  DISABLED' if u['disabled'] else ''}")
        elif args.command == 'add':
            auth.create_user(args.username, ask_password())
            print(f'Created "{auth.normalize_username(args.username)}".')
        elif args.command == 'passwd':
            auth.get_user(args.username)   # fail before asking for a password
            auth.set_password(args.username, ask_password())
            print('Password changed.')
        elif args.command in ('disable', 'enable'):
            auth.set_disabled(args.username, args.command == 'disable')
            print(f'Account {args.command}d.')
        elif args.command == 'assign-jobs':
            user = auth.get_user(args.username)
            os.chdir(Path(__file__).resolve().parent)   # jobs.py uses jobs.db in the working directory
            import jobs
            print(f"{jobs.assign_unowned_jobs(user['id'])} job(s) assigned to \"{user['username']}\".")
    except auth.AuthError as e:
        print(f'Error: {e}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
