# Bundled noVNC

The `core/` and `vendor/pako/` folders are noVNC 1.7.0, unmodified, from
https://github.com/novnc/noVNC/archive/refs/tags/v1.7.0.tar.gz
(SHA-256 `b1003a11b6e6e8d8f7f5e5586daae7f8ca651d8aee0aa155ff9ac841c48f52c6`).

noVNC's core is licensed under the MPL 2.0 (`LICENSE.MPL-2.0`, terms in `LICENSE.txt`, authors in
`AUTHORS`); pako is MIT (`vendor/pako/LICENSE`). To update, replace these folders with those of a
newer release and run `just check`.
