# Where you are

The factory's database VM. PostgreSQL 16 runs here under the keeper (`app status`, `app log`), its data in
`/srv/pgdata`. Nobody is expected to talk to you: the hub uses the database through the box's port and never sends
this box a turn. If you are asked something, answer from `app status` and the server's log, and change nothing.
