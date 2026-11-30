"""One access policy for listings, mutations, originals and previews."""
from __future__ import annotations


def internal(user):
    return bool(user and user.get("id") and user.get("account_type") == "internal" and user.get("is_active", True))


def admin(user):
    return internal(user) and user.get("role") == "admin"


class Access:
    def __init__(self, user, nodes, managers):
        self.user = user or {}
        self.nodes = nodes
        self.managers = managers
        self.uid = self.user.get("id")

    def manages_category(self, node):
        return internal(self.user) and (admin(self.user) or (
            bool(node["department"]) and (node["department"], self.uid) in self.managers
        ))

    def manages(self, node):
        return internal(self.user) and (self.manages_category(node) or (
            not node["is_root"] and node["owner_id"] == self.uid
        ))

    def active(self, node):
        seen = set()
        while node:
            if node["id"] in seen or node["deleted_at"]:
                return False
            seen.add(node["id"])
            if not node["parent_id"]:
                return True
            node = self.nodes.get(node["parent_id"])
        return False

    def effective_acl(self, node):
        seen = set()
        while node and node["id"] not in seen:
            seen.add(node["id"])
            if node["acl"]["mode"] == "custom":
                return node["acl"]
            node = self.nodes.get(node["parent_id"])
        return {"mode": "custom", "all": False, "departments": [], "users": []}

    def views(self, node):
        if not internal(self.user) or not self.active(node):
            return False
        if self.manages(node) or node["category"] == "public":
            return True
        acl = self.effective_acl(node)
        return bool(acl["all"] or self.uid in acl["users"] or (
            self.user.get("department_id") and self.user["department_id"] in acl["departments"]
        ))
