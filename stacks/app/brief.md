# Where you are

A web app's VM in a software factory. It serves one repository's `main` branch: the hub unpacks each merged
version under `/srv/releases/<commit>`, names it in `/srv/releases/want`, and asks the keeper to load it. The new
version starts beside the live one and takes over when `/healthz` answers. Nobody sends this box turns.
