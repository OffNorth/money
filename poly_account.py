"""Vérification LECTURE SEULE du compte Polymarket : aucun ordre, aucun achat, aucune vente.

    py -3.12 poly_account.py

Lit la configuration dans le fichier `.env` de ce dossier (jamais dans le code, jamais affichée) :
    POLY_PRIVATE_KEY=...   clé privée du signer (le script n'en affiche que « présente / absente »)
    POLY_FUNDER=0x...      adresse du compte qui détient les fonds (adresse « API » de Polymarket)
    POLY_SIGNER=0x...      (facultatif) adresse du signer attendue : le script vérifie que la clé lui correspond
    POLY_SIGNATURE_TYPE=1  1 = compte e-mail (proxy Magic), 2 = portefeuille navigateur (Safe), 0 = adresse directe,
                           3 = portefeuille de dépôt récent (si la bibliothèque le gère)

Ce que ça fait : (1) calcule l'adresse correspondant à la clé et la compare à POLY_SIGNER ; (2) génère les identifiants d'API
(signature d'un message, aucun transfert) ; (3) lit le solde disponible pour trader ; (4) si le solde est à 0, essaie les autres
types de signature (lecture seule) et dit lequel mettre dans .env. Installation : pip install py-clob-client (Python 3.12).
"""
from __future__ import annotations
import pathlib
import sys

ENV_FILE = pathlib.Path(__file__).parent / ".env"
HOST = "https://clob.polymarket.com"
CHAIN_ID = 137
SIG_TYPES = (0, 1, 2, 3)


def load_env(path: pathlib.Path = ENV_FILE) -> dict:
    """Lit un fichier KEY=VALUE (commentaires # et guillemets acceptés). Renvoie un dict ; ne touche pas à os.environ."""
    out: dict = {}
    if not path.exists():
        return out
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def mask(secret: str) -> str:
    """Pour l'affichage : jamais la clé, seulement sa longueur."""
    return f"(présente, {len(secret)} caractères)" if secret else "(ABSENTE)"


def normalize_key(key: str) -> str:
    key = (key or "").strip()
    return key if key.startswith("0x") or not key else "0x" + key


def balance_usd(bal) -> float | None:
    """Le CLOB renvoie le solde en millionièmes de dollar (« 50000000 » = 50 $). None si illisible."""
    try:
        return float(bal.get("balance", 0)) / 1e6
    except Exception:
        return None


def derive_address(private_key: str) -> str:
    try:
        from eth_account import Account
    except ImportError:
        raise SystemExit("Bibliothèque manquante : exécute  py -3.12 -m pip install py-clob-client")
    return Account.from_key(normalize_key(private_key)).address


def _read_balance(key: str, funder: str, sig_type: int):
    """Une lecture de solde pour un type de signature donné. Lève une exception si la bibliothèque/l'API refuse."""
    from py_clob_client.client import ClobClient
    from py_clob_client.clob_types import AssetType, BalanceAllowanceParams
    client = ClobClient(HOST, key=normalize_key(key), chain_id=CHAIN_ID, signature_type=sig_type, funder=funder)
    client.set_api_creds(client.create_or_derive_api_creds())           # signature d'un message : aucun transfert, aucun ordre
    return client.get_balance_allowance(BalanceAllowanceParams(asset_type=AssetType.COLLATERAL, signature_type=sig_type))


def check(env: dict | None = None, out=print, probe: bool | None = None) -> dict:
    """Vérifications en lecture seule. Renvoie un résumé (sans aucun secret).
    probe=None : essaie les autres types de signature seulement si le solde est à 0."""
    env = load_env() if env is None else env
    key = env.get("POLY_PRIVATE_KEY", "")
    funder = env.get("POLY_FUNDER", "")
    expected = env.get("POLY_SIGNER", "")
    sig_type = int(env.get("POLY_SIGNATURE_TYPE", "1") or 1)
    res = {"key_present": bool(key), "funder": funder, "signature_type": sig_type}
    out(f"Clé privée : {mask(key)}")
    if not key:
        out("→ crée le fichier .env (copie .env.example) et renseigne POLY_PRIVATE_KEY, POLY_FUNDER et POLY_SIGNER.")
        return res
    addr = derive_address(key)
    res["signer_address"] = addr
    out(f"Adresse du signer calculée à partir de la clé : {addr}")
    if expected:
        res["signer_matches"] = addr.lower() == expected.lower()
        out("Correspond à POLY_SIGNER : " + ("OUI" if res["signer_matches"] else f"NON (attendu {expected}) → mauvaise clé ?"))
    if not funder:
        out("POLY_FUNDER manquant.")
        return res
    from poly_chain import pusd_balance
    onchain = pusd_balance(funder)
    res["pusd_onchain"] = onchain
    out(f"Solde pUSD sur la blockchain pour {funder[:8]}… : " + (f"{onchain:,.2f} $" if onchain is not None else "illisible"))
    try:
        import py_clob_client  # noqa: F401
    except ImportError:
        raise SystemExit("Bibliothèque manquante : exécute  py -3.12 -m pip install py-clob-client")
    bal = _read_balance(key, funder, sig_type)
    usd = balance_usd(bal)
    res["balance_usd"] = usd
    out("Identifiants d'API : générés (non affichés).")
    out(f"Solde disponible pour trader (type de signature {sig_type}, funder {funder[:8]}…) : "
        + (f"{usd:,.2f} $" if usd is not None else str(bal)))
    allow = bal.get("allowances", {}) if isinstance(bal, dict) else {}
    nonzero = sum(1 for v in allow.values() if str(v) not in ("0", "", "None"))
    out(f"Autorisations de trading actives : {nonzero}/{len(allow)}")
    if probe or (probe is None and not usd):
        out("Solde nul ou demandé : essai des autres types de signature (lecture seule)…")
        found = {}
        for st in SIG_TYPES:
            try:
                u = balance_usd(_read_balance(key, funder, st))
                out(f"   type {st} : " + (f"{u:,.2f} $" if u is not None else "illisible"))
                if u:
                    found[st] = u
            except Exception as e:
                out(f"   type {st} : non utilisable ({type(e).__name__})")
        res["probe"] = found
        if found:
            best = max(found, key=found.get)
            out(f"→ solde trouvé avec le type {best} : mets  POLY_SIGNATURE_TYPE={best}  dans .env.")
            if best == 3:
                out("  (type 3 = portefeuille de dépôt : l'ancien SDK py-clob-client ne sait pas signer ses ordres ; "
                    "utiliser le SDK officiel « polymarket-client », voir sdk_probe.py)")
        else:
            out("→ aucun solde visible par l'API avec ce funder. Vérifie POLY_FUNDER (adresse « API only » de Polymarket) "
                "ou attends la confirmation du dépôt.")
    return res


if __name__ == "__main__":
    check(probe=True if "--probe" in sys.argv else None)
    sys.exit(0)
