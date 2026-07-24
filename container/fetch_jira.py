#!/usr/bin/env python3
"""Jira Cloud REST fetchers (no LLM).

Uses the enhanced-search endpoint POST /rest/api/3/search/jql (the old
GET /rest/api/3/search is deprecated) with nextPageToken pagination.
Auth: Basic (ATLASSIAN_EMAIL + ATLASSIAN_API_TOKEN).
"""
import os

import requests

SITE = os.environ.get("ATLASSIAN_SITE", "https://sortedgroup.atlassian.net").rstrip("/")
OWNER_NAME = os.environ.get("OWNER_NAME", "Tom Dootson")

TIMEOUT = 60
PAGE_SIZE = 100
MAX_PAGES = 10  # hard stop; 1000 issues is far beyond the real queue

FIELDS_ASSIGNED = [
    "summary", "status", "priority", "updated", "created", "duedate",
    "issuetype", "project", "reporter", "assignee", "labels", "components",
    "comment", "customfield_10128", "customfield_10002",
    "customfield_10078", "customfield_10111", "customfield_10159",
    "customfield_10073", "customfield_10329", "subtasks", "issuelinks",
]
# internal time-logging tickets — never actionable, excluded from the queue
EXCLUDED_KEYS = ("CS-268", "CS-259", "CS-35")

JQL_ASSIGNED = ("assignee = currentUser() AND statusCategory != Done "
                "AND key NOT IN (%s) "
                "ORDER BY priority DESC, updated ASC"
                % ", ".join(EXCLUDED_KEYS))

FIELDS_MENTIONS = ["summary", "status", "priority", "project", "comment",
                   "customfield_10002"]
JQL_MENTIONS = ('comment ~ "%s" AND updated >= -30d AND key NOT IN (%s) '
                'ORDER BY updated DESC'
                % (OWNER_NAME, ", ".join(EXCLUDED_KEYS)))


def _auth():
    email = os.environ.get("ATLASSIAN_EMAIL")
    token = os.environ.get("ATLASSIAN_API_TOKEN")
    if not email or not token:
        raise RuntimeError("ATLASSIAN_EMAIL / ATLASSIAN_API_TOKEN not set")
    return (email, token)


def search_jql(jql, fields, max_results=PAGE_SIZE):
    """Run an enhanced-search JQL query, following nextPageToken pagination."""
    url = SITE + "/rest/api/3/search/jql"
    auth = _auth()
    issues, token = [], None
    for _ in range(MAX_PAGES):
        body = {"jql": jql, "fields": fields, "maxResults": max_results}
        if token:
            body["nextPageToken"] = token
        r = requests.post(url, json=body, auth=auth, timeout=TIMEOUT,
                          headers={"Accept": "application/json"})
        if r.status_code != 200:
            raise RuntimeError("Jira search failed: HTTP %s %s"
                               % (r.status_code, r.text[:300]))
        page = r.json()
        issues.extend(page.get("issues") or [])
        token = page.get("nextPageToken")
        if not token or page.get("isLast"):
            break
    return issues


def fetch_assigned():
    return search_jql(JQL_ASSIGNED, FIELDS_ASSIGNED)


def fetch_mentions():
    return search_jql(JQL_MENTIONS, FIELDS_MENTIONS)
