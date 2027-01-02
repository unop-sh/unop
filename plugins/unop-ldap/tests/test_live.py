"""The same with a real directory. UNOP_TEST_LDAP and UNOP_TEST_AD are HOST:PORT_LDAPS:PORT_LDAP,CA_FILE."""

import asyncio
import os
from typing import Any

import pytest
from unop.contracts import Request, Response
from unop_ldap import Ldap, escape_dn

LABS = {"openldap": ("UNOP_TEST_LDAP", "dc=example,dc=com", "cn=unop,dc=example,dc=com:Lab-pass-1", "uid"),
        "ad": ("UNOP_TEST_AD", "dc=corp,dc=example,dc=com", "Administrator@corp.example.com:Lab-pass-1", "cn")}
WRITE = ["objectClass", "cn", "sn", "uid", "ou", "title", "description", "member", "sAMAccountName", "jpegPhoto"]


@pytest.mark.parametrize("scheme", ["ldaps", "ldap"])
@pytest.mark.parametrize("kind", LABS)
def test_a_real_directory(kind: str, scheme: str) -> None:
    variable, base, secret, key = LABS[kind]
    if not (given := os.environ.get(variable)):
        pytest.skip(f"set {variable}=HOST:PORT_LDAPS:PORT_LDAP,CA_FILE")
    address, ca = given.split(",")
    host, secure, plain = address.split(":")
    driver = Ldap(ca_file=ca, write=WRITE)

    def ask(op: str, name: str, login: str = secret, **args: Any) -> Response:
        request = driver.canonicalize(Request("d", op, f"{scheme}://{host}:{secure if scheme == 'ldaps' else plain}/{name}", args))
        return asyncio.run(driver.send(request, login, "k", 20))

    def good(op: str, name: str, **args: Any) -> Any:
        reply = ask(op, name, **args)
        assert reply.effect == "applied", reply
        return reply.body

    lab = f"ou=lab-{scheme},{base}"
    good("ADD", lab, attributes={"objectClass": ["organizationalUnit"], "ou": f"lab-{scheme}"})
    ann, group = f"{key}={escape_dn('smith, änn')},{lab}", f"cn=vpn-{scheme},{lab}"
    person = {"objectClass": ["inetOrgPerson"] if kind == "openldap" else ["user"], "cn": "smith, änn", "sn": "Smith", "title": "Clerk"}
    good("ADD", ann, attributes=person | ({"uid": "smith, änn"} if key == "uid" else {}))
    assert "entryAlreadyExists" in str(ask("ADD", ann, attributes=person).body)
    [found] = good("SEARCH", lab, where={"cn": "smith, änn"}, attributes=["cn", "title"])["entries"]
    assert found["attributes"] == {"cn": ["smith, änn"], "title": ["Clerk"]}
    assert good("SEARCH", lab, where={"cn": "*"})["entries"] == []  # only a character
    assert len(good("SEARCH", lab, filter="(&(cn=smith*)(!(title=Boss)))")["entries"]) == 1
    changed = good("MODIFY", ann, replace={"title": "Engineer", "description": "new", "jpegPhoto": {"base64": "/9j/4AAQ"}})
    assert changed["before"] == {"title": ["Clerk"], "description": [], "jpegPhoto": []}
    assert good("MODIFY", ann, replace=changed["before"])["before"] == {"title": ["Engineer"], "description": ["new"], "jpegPhoto": [{"base64": "/9j/4AAQ"}]}
    good("ADD", group, attributes={"objectClass": ["groupOfNames"], "cn": f"vpn-{scheme}", "member": lab} if kind == "openldap" else {"objectClass": ["group"], "cn": f"vpn-{scheme}"})
    assert [good(op, group, member=found["dn"])["changed"] for op in ("GROUP_ADD", "GROUP_ADD", "GROUP_REMOVE", "GROUP_REMOVE")] == [True, False, True, False]
    if kind == "ad":
        good("GROUP_ADD", group, member=found["dn"])
        assert len(good("SEARCH", lab, filter=f"(memberOf={group})")["entries"]) == 1
    before = good("DELETE", ann)["before"]
    assert before["title"] == ["Clerk"] and "noSuchObject" in str(ask("DELETE", ann).body)
    for number in range(1100 if scheme == "ldaps" else 3):  # more than one page, and more than the 1000 of Active Directory
        good("ADD", f"cn=n{number},{lab}", attributes={"objectClass": ["organizationalRole"] if kind == "openldap" else ["contact"], "cn": f"n{number}"})
    wrong = ask("SEARCH", lab, login=secret + "x")
    assert wrong.effect == "none" and "invalidCredentials" in str(wrong.body)
    names = [entry["dn"] for entry in good("SEARCH", lab, attributes=["cn"], scope="one", limit=5000)["entries"]]
    assert len(names) == (1101 if scheme == "ldaps" else 4)
