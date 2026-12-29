"""GitHub over its REST API (version 2026-03-10). There is no operation that deletes anything.

Scopes are the permissions of a fine-grained token, as docs.github.com lists them. GitHub takes no
idempotency key, so no write here is safe to repeat.
"""

from datetime import datetime
from typing import Annotated, Any, Literal
from urllib.parse import quote

from pydantic import AfterValidator, ConfigDict, Field

from ...contract import Contract
from ..contract import ConnectorInfo, IntegrationFailure, RiskClass
from ..contract import IntegrationErrorCode as Code
from .base import Call, Connector, Page, Paged, operation

READ, WRITE = RiskClass.READ_ONLY, RiskClass.EXTERNAL_WRITE
BODY, SHORT_BODY, PATCH = 4000, 500, 2000
SECONDARY_WAIT = 60  # GitHub asks for at least a minute when it names no time


def _not_dots(value: str) -> str:
    if value in (".", ".."):
        raise ValueError("not a name")
    return value


def _ref(value: str) -> str:
    """A branch, tag or commit that cannot climb out of its place in a path."""
    if value.startswith(("-", "/")) or value.endswith(("/", ".")) or ".." in value:
        raise ValueError("not a ref")
    if any(part in ("", ".") for part in value.split("/")):
        raise ValueError("not a ref")
    return value


Owner = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,38}$")]
RepoName = Annotated[str, Field(pattern=r"^[A-Za-z0-9._-]{1,100}$"), AfterValidator(_not_dots)]
Ref = Annotated[str, Field(pattern=r"^[A-Za-z0-9._/@+=-]{1,250}$"), AfterValidator(_ref)]
Head = Annotated[str, Field(pattern=r"^([A-Za-z0-9][A-Za-z0-9_-]{0,38}:)?[A-Za-z0-9._/@+=-]{1,250}$")]
Number = Annotated[int, Field(ge=1, le=2**53)]
Title = Annotated[str, Field(min_length=1, max_length=256)]
Text = Annotated[str, Field(max_length=65536)]
Label = Annotated[str, Field(min_length=1, max_length=50, pattern=r"^[^,]+$")]
State = Literal["open", "closed", "all"]


# ---- inputs


class RepoArgs(Contract):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    owner: Owner
    repo: RepoName

    @property
    def path(self) -> str:
        return f"/repos/{self.owner}/{self.repo}"


class NumberArgs(RepoArgs):
    number: Number


class IssueListArgs(RepoArgs, Paged):
    state: State = "open"
    labels: list[Label] = Field([], max_length=20)


class CommentsArgs(NumberArgs, Paged):
    pass


class PullListArgs(RepoArgs, Paged):
    state: State = "open"
    head: Head | None = Field(None, description="owner:branch")
    base: Ref | None = None


class FilesArgs(NumberArgs, Paged):
    pass


class ChecksArgs(RepoArgs, Paged):
    ref: Ref


class SearchArgs(Paged):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    query: str = Field(min_length=1, max_length=256)
    sort: Literal["comments", "created", "updated"] | None = None
    order: Literal["asc", "desc"] = "desc"


class IssueCreateArgs(RepoArgs):
    title: Title
    body: Text = ""
    labels: list[Label] = Field([], max_length=20)


class CommentCreateArgs(NumberArgs):
    body: str = Field(min_length=1, max_length=65536)


class PullCreateArgs(RepoArgs):
    title: Title
    head: Head
    base: Ref
    body: Text = ""
    draft: bool = False


class MergeArgs(NumberArgs):
    sha: str = Field(pattern=r"^[0-9a-f]{40}$", description="the head commit that was looked at")
    method: Literal["merge", "squash", "rebase"] = "merge"


# ---- outputs


class Repo(Contract):
    full_name: str
    description: str
    private: bool
    archived: bool
    default_branch: str
    language: str | None
    stars: int
    open_issues: int
    url: str
    created_at: datetime | None
    updated_at: datetime | None
    pushed_at: datetime | None


class Issue(Contract):
    number: int
    title: str
    state: str
    author: str
    labels: list[str]
    body: str
    url: str
    comments: int | None = None
    is_pull_request: bool = False
    repository: str | None = None  # in search results
    created_at: datetime | None
    updated_at: datetime | None
    closed_at: datetime | None


class Pull(Contract):
    number: int
    title: str
    state: str
    author: str
    labels: list[str]
    body: str
    url: str
    draft: bool
    head: str
    head_sha: str
    base: str
    merged: bool | None = None
    mergeable: bool | None = None
    changed_files: int | None = None
    additions: int | None = None
    deletions: int | None = None
    created_at: datetime | None
    updated_at: datetime | None
    closed_at: datetime | None
    merged_at: datetime | None


class Comment(Contract):
    id: int
    author: str
    body: str
    url: str
    created_at: datetime | None
    updated_at: datetime | None


class ChangedFile(Contract):
    filename: str
    previous_filename: str | None
    status: str
    additions: int
    deletions: int
    patch: str


class Check(Contract):
    name: str
    status: str
    conclusion: str | None
    app: str | None
    url: str
    started_at: datetime | None
    completed_at: datetime | None


class Merged(Contract):
    merged: bool
    sha: str
    message: str


class Issues(Page):
    items: list[Issue]


class Pulls(Page):
    items: list[Pull]


class Comments(Page):
    items: list[Comment]


class Files(Page):
    items: list[ChangedFile]


class Checks(Page):
    total: int
    items: list[Check]


class Found(Page):
    total: int
    incomplete: bool
    items: list[Issue]


# ---- from GitHub's shapes to ours


def _cut(text: Any, limit: int) -> str:
    text = text or ""
    return text if len(text) <= limit else text[:limit] + " [cut]"


def _login(item: dict) -> str:
    return (item.get("user") or {}).get("login") or ""


def _common(item: dict, body: int) -> dict[str, Any]:
    return {
        "number": item["number"],
        "title": _cut(item["title"], 300),
        "state": item["state"],
        "author": _login(item),
        "labels": [x["name"] if isinstance(x, dict) else x for x in item.get("labels") or []][:50],
        "body": _cut(item.get("body"), body),
        "url": item["html_url"],
        "created_at": item.get("created_at"),
        "updated_at": item.get("updated_at"),
        "closed_at": item.get("closed_at"),
    }


def _issue(item: dict, body: int = SHORT_BODY) -> Issue:
    repository = item.get("repository_url")
    return Issue(
        **_common(item, body),
        comments=item.get("comments"),
        is_pull_request="pull_request" in item,
        repository="/".join(repository.split("/")[-2:]) if repository else None,
    )


def _pull(item: dict, body: int = SHORT_BODY) -> Pull:
    return Pull(
        **_common(item, body),
        draft=bool(item.get("draft")),
        head=item["head"]["label"] or item["head"]["ref"],
        head_sha=item["head"]["sha"],
        base=item["base"]["ref"],
        merged_at=item.get("merged_at"),
        **{k: item.get(k) for k in ("merged", "mergeable", "changed_files", "additions", "deletions")},
    )


def _comment(item: dict) -> Comment:
    return Comment(
        id=item["id"],
        author=_login(item),
        body=_cut(item.get("body"), BODY),
        url=item["html_url"],
        created_at=item.get("created_at"),
        updated_at=item.get("updated_at"),
    )


def _list(data: Any) -> list:
    if not isinstance(data, list):
        raise TypeError("not a list")
    return data


class GitHubConnector(Connector):
    info = ConnectorInfo(
        id="github",
        version="1.0.0",
        provider="GitHub",
        auth="optional",
        description="Repositories, issues, pull requests and check runs. Public reads work without a token.",
    )
    default_endpoint = "https://api.github.com"
    health_path = "/rate_limit"  # does not count against the limit
    request_id_header = "x-github-request-id"
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2026-03-10",
        "User-Agent": "forge",
    }

    def failure(self, response, token):
        failure = super().failure(response, token)
        if failure.error.code == Code.RATE_LIMIT and failure.error.retry_after_seconds is None:
            failure.error.retry_after_seconds = SECONDARY_WAIT
        return failure

    # ---- reading

    @operation(risk=READ, idempotent=True, scopes=("metadata:read",), target="{owner}/{repo}")
    async def repo_get(self, call: Call, args: RepoArgs) -> Repo:
        """Facts about a repository."""
        r = await call.get(args.path)
        return Repo(
            full_name=r["full_name"],
            description=_cut(r.get("description"), SHORT_BODY),
            private=r["private"],
            archived=r["archived"],
            default_branch=r["default_branch"],
            language=r.get("language"),
            stars=r["stargazers_count"],
            open_issues=r["open_issues_count"],
            url=r["html_url"],
            created_at=r.get("created_at"),
            updated_at=r.get("updated_at"),
            pushed_at=r.get("pushed_at"),
        )

    @operation(risk=READ, idempotent=True, scopes=("issues:read",), target="{owner}/{repo}")
    async def issue_list(self, call: Call, args: IssueListArgs) -> Issues:
        """Issues of a repository, without pull requests, so a page can hold fewer than asked for."""
        params = {"state": args.state}
        if args.labels:
            params["labels"] = ",".join(args.labels)
        data, cursor = await call.get_page(f"{args.path}/issues", args, params)
        return Issues(items=[_issue(i) for i in _list(data) if "pull_request" not in i], next_cursor=cursor)

    @operation(risk=READ, idempotent=True, scopes=("issues:read",), target="{owner}/{repo}#{number}")
    async def issue_get(self, call: Call, args: NumberArgs) -> Issue:
        """One issue with its text."""
        return _issue(await call.get(f"{args.path}/issues/{args.number}"), BODY)

    @operation(risk=READ, idempotent=True, scopes=("issues:read",), target="{owner}/{repo}#{number}")
    async def issue_comments(self, call: Call, args: CommentsArgs) -> Comments:
        """The comments on an issue or on the conversation of a pull request."""
        data, cursor = await call.get_page(f"{args.path}/issues/{args.number}/comments", args)
        return Comments(items=[_comment(c) for c in _list(data)], next_cursor=cursor)

    @operation(risk=READ, idempotent=True, scopes=("pull_requests:read",), target="{owner}/{repo}")
    async def pr_list(self, call: Call, args: PullListArgs) -> Pulls:
        """Pull requests of a repository."""
        params = {"state": args.state, "head": args.head, "base": args.base}
        data, cursor = await call.get_page(
            f"{args.path}/pulls", args, {k: v for k, v in params.items() if v is not None}
        )
        return Pulls(items=[_pull(p) for p in _list(data)], next_cursor=cursor)

    @operation(risk=READ, idempotent=True, scopes=("pull_requests:read",), target="{owner}/{repo}#{number}")
    async def pr_get(self, call: Call, args: NumberArgs) -> Pull:
        """One pull request, with its head commit and whether it can be merged."""
        return _pull(await call.get(f"{args.path}/pulls/{args.number}"), BODY)

    @operation(risk=READ, idempotent=True, scopes=("pull_requests:read",), target="{owner}/{repo}#{number}")
    async def pr_files(self, call: Call, args: FilesArgs) -> Files:
        """The files a pull request changes, with the start of each patch."""
        data, cursor = await call.get_page(f"{args.path}/pulls/{args.number}/files", args)
        items = [
            ChangedFile(
                filename=f["filename"],
                previous_filename=f.get("previous_filename"),
                status=f["status"],
                additions=f["additions"],
                deletions=f["deletions"],
                patch=_cut(f.get("patch"), PATCH),
            )
            for f in _list(data)
        ]
        return Files(items=items, next_cursor=cursor)

    @operation(risk=READ, idempotent=True, scopes=("checks:read",), target="{owner}/{repo}@{ref}")
    async def checks_list(self, call: Call, args: ChecksArgs) -> Checks:
        """The check runs (CI) of a branch, tag or commit. Old-style commit statuses are not among them."""
        data, cursor = await call.get_page(f"{args.path}/commits/{quote(args.ref)}/check-runs", args)
        items = [
            Check(
                name=c["name"],
                status=c["status"],
                conclusion=c.get("conclusion"),
                app=(c.get("app") or {}).get("slug"),
                url=c.get("html_url") or "",
                started_at=c.get("started_at"),
                completed_at=c.get("completed_at"),
            )
            for c in _list(data["check_runs"])
        ]
        return Checks(total=data["total_count"], items=items, next_cursor=cursor)

    @operation(risk=READ, idempotent=True, target="{query}")
    async def search_issues(self, call: Call, args: SearchArgs) -> Found:
        """Search issues and pull requests. Add is:issue or is:pull-request to the query."""
        params = {"q": args.query}
        if args.sort:
            params |= {"sort": args.sort, "order": args.order}
        data, cursor = await call.get_page("/search/issues", args, params)
        return Found(
            total=data["total_count"],
            incomplete=data["incomplete_results"],
            items=[_issue(i) for i in _list(data["items"])],
            next_cursor=cursor,
        )

    # ---- writing

    @operation(risk=WRITE, scopes=("issues:write",), target="{owner}/{repo}")
    async def issue_create(self, call: Call, args: IssueCreateArgs) -> Issue:
        """Open an issue. GitHub drops labels silently without push access."""
        payload: dict[str, Any] = {"title": args.title, "body": args.body}
        if args.labels:
            payload["labels"] = args.labels
        return _issue((await call.request("POST", f"{args.path}/issues", json=payload)).json(), BODY)

    @operation(risk=WRITE, scopes=("issues:write",), target="{owner}/{repo}#{number}")
    async def comment_create(self, call: Call, args: CommentCreateArgs) -> Comment:
        """Comment on an issue or pull request."""
        path = f"{args.path}/issues/{args.number}/comments"
        return _comment((await call.request("POST", path, json={"body": args.body})).json())

    @operation(risk=WRITE, scopes=("pull_requests:write",), target="{owner}/{repo} {head} -> {base}")
    async def pr_create(self, call: Call, args: PullCreateArgs) -> Pull:
        """Open a pull request for a branch that is already pushed."""
        payload = args.model_dump(include={"title", "head", "base", "body", "draft"})
        return _pull((await call.request("POST", f"{args.path}/pulls", json=payload)).json(), BODY)

    @operation(risk=RiskClass.DESTRUCTIVE, scopes=("contents:write",), target="{owner}/{repo}#{number}")
    async def pr_merge(self, call: Call, args: MergeArgs) -> Merged:
        """Merge a pull request, only while its head is still the given commit."""
        payload = {"sha": args.sha, "merge_method": args.method}
        try:
            response = await call.request("PUT", f"{args.path}/pulls/{args.number}/merge", json=payload)
        except IntegrationFailure as e:
            if e.error.code == Code.CONFLICT:
                e.error.remediation = "Look at the pull request again: it changed or cannot be merged yet."
            raise
        r = response.json()
        return Merged(merged=r["merged"], sha=r["sha"], message=_cut(r["message"], SHORT_BODY))
