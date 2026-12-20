# apt-repo-sizes

Estimate how much storage each apt repository on a package server uses, without
downloading any packages.

The script crawls the server's HTML directory listings to find every
`dists/<suite>/Release`, reads the `Packages` and `Sources` indices each one
lists, and adds up the `Size` of every file they reference. Nothing in `pool/`
is fetched, so a run downloads tens of megabytes of indices rather than
hundreds of gigabytes of packages.

It needs only Python 3 and its standard library.

## Usage

```
./apt_repo_sizes.py https://apt.example.com/
```

| Option | What it does |
|---|---|
| `--repo NAME` | Only look at this repo, e.g. `ubuntu` or `vendor/debian`. Repeatable. |
| `--suites` | Also show each repo's size per suite. |
| `--breakdown` | Also show a table of unique size by release and upstream component (`main`, `universe`, ...). |
| `--pockets` | With `--breakdown`, keep `-updates`, `-security`, `-backports` and `-proposed` as separate rows instead of folding them into their release. |
| `--json` | Print JSON instead of tables. |
| `--cacert FILE` | Also trust this CA bundle, for servers with an internal CA. |
| `-j N` | Parallel downloads (default 8). |

Example:

```
$ ./apt_repo_sizes.py https://apt.example.com/ --repo debian --breakdown --pockets
REPO     SUITES    FILES     APPARENT       UNIQUE
debian        4   223959    664.6 GiB    210.3 GiB
--------------------------------------------------
TOTAL         4   223959    664.6 GiB    210.3 GiB

debian: unique size by release and upstream component
  RELEASE                       contrib               main  non-free-firmware           universe          ALL
  trixie                        1.3 GiB          111.7 GiB          388.8 MiB           30.0 KiB    113.4 GiB
  trixie-backports            277.6 MiB           73.3 GiB          645.2 MiB                  -     74.2 GiB
  trixie-security              35.0 MiB           33.9 GiB           11.0 MiB                  -     33.9 GiB
  trixie-updates                      -          698.8 KiB                  -                  -    698.8 KiB
  ALL                           1.6 GiB          207.7 GiB            1.0 GiB           30.0 KiB    210.3 GiB
```

## Reading the numbers

- **APPARENT** is the size of the published tree as a client sees it, counting
  a file once per place it is published.
- **UNIQUE** counts identical content once. This is closer to real disk use
  when the server hardlinks published files out of a shared pool, as
  [aptly](https://www.aptly.info/) does. The `TOTAL` row's UNIQUE also removes
  duplicates across repos.
- In the `--breakdown` table, a row or column total can be less than the sum of
  its cells, because files shared between cells are counted once.
- The upstream component comes from each package's `Section` field
  (`universe/net` is universe, a bare `net` is main), not from where the
  server publishes it. Packages with a missing or unusual `Section` are
  counted as `main`.

## Limitations

- The server must serve HTML directory listings (such as nginx `autoindex` or
  Apache `mod_autoindex`). Servers that don't list directories, including many
  CDN-fronted mirrors, won't work.
- It counts what is currently published. It can't see unpublished snapshots or
  mirrors, a repository manager's database, or files left in `pool/` that no
  index references. The indices themselves aren't counted either.

## License

This code was written by an AI model (Claude) and is not believed to be
subject to copyright. To the extent any copyright does exist, it is dedicated
to the public domain under
[CC0 1.0](https://creativecommons.org/publicdomain/zero/1.0/).
