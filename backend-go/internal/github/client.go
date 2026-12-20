// Package github provides a thin GitHub REST API v3 client.
package github

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"math"
	"net/http"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/flipslidersand/github-engineer-dashboard/backend-go/internal/model"
)

const (
	defaultBaseURL = "https://api.github.com"
	reposPageSize  = 100
	reposMaxPages  = 10

	// maxResponseBodyBytes caps how much of a general JSON API response body
	// we'll read. GitHub JSON payloads (repo/PR/issue objects, review lists,
	// etc.) are normally well under this; a pathological or misbehaving
	// upstream response hitting the cap is treated as an error rather than
	// truncated-and-parsed, since truncated JSON can't be unmarshaled anyway.
	maxResponseBodyBytes = 10 * 1024 * 1024 // 10MB

	// maxDiffBodyBytes caps GetPRDiff's raw (non-JSON) diff text. Kept in
	// line with the equivalent Python fix (get_pr_diff's max_bytes, #126),
	// which truncates at 200KB. Go's client currently returns an error at
	// the cap rather than truncating; per-endpoint truncation semantics are
	// a possible follow-up if a truncated-but-usable diff is ever needed.
	maxDiffBodyBytes = 200 * 1024 // 200KB
)

// Error is returned when GitHub responds with a non-2xx status.
type Error struct {
	StatusCode int
	Message    string
	// Headers carries the relevant response headers (at least
	// X-RateLimit-Remaining and Retry-After) so callers can distinguish real
	// rate-limit exhaustion from an unrelated 403 (e.g. permissions/SAML
	// enforcement), which GitHub signals via headers, not the status code
	// alone.
	Headers http.Header
}

func (e *Error) Error() string {
	return fmt.Sprintf("GitHub API error %d: %s", e.StatusCode, e.Message)
}

// RateLimitExhausted reports whether the response headers indicate real
// rate-limit exhaustion (X-RateLimit-Remaining: 0, or a Retry-After hint for
// secondary rate limits) rather than an unrelated 403.
func (e *Error) RateLimitExhausted() bool {
	if e.Headers == nil {
		return false
	}
	return e.Headers.Get("X-RateLimit-Remaining") == "0" || e.Headers.Get("Retry-After") != ""
}

// Client holds the HTTP client and auth credentials.
type Client struct {
	token      string
	baseURL    string
	httpClient *http.Client
	// TokenFingerprint identifies this client's token without exposing it.
	// Callers must scope any cache key by this value — without it, a
	// response fetched with one token gets cached under a
	// token-independent key and served to any other caller presenting a
	// *different* token for the same URL within the TTL window, a
	// cross-tenant private-data leak on a shared dashboard instance
	// (Issue #130).
	TokenFingerprint string
}

// New creates a Client with its own dedicated *http.Client. Prefer
// NewWithClient across requests in a long-running server so connections to
// GitHub are pooled instead of a fresh TCP/TLS handshake per Client.
func New(token, baseURL string) *Client {
	return NewWithClient(token, baseURL, &http.Client{Timeout: 10 * time.Second})
}

// NewWithClient creates a Client backed by an existing *http.Client, letting
// callers share one connection-pooled client across many Client instances
// (e.g. one per request, each with a different token) instead of paying for
// a new TCP/TLS handshake to api.github.com on every request.
func NewWithClient(token, baseURL string, httpClient *http.Client) *Client {
	if baseURL == "" {
		baseURL = defaultBaseURL
	}
	sum := sha256.Sum256([]byte(token))
	return &Client{
		token:            token,
		baseURL:          strings.TrimRight(baseURL, "/"),
		httpClient:       httpClient,
		TokenFingerprint: hex.EncodeToString(sum[:])[:16],
	}
}

// get issues a GET request and returns the response body, or a *Error.
func (c *Client) get(ctx context.Context, path string) ([]byte, error) {
	return c.getWithAccept(ctx, path, "application/vnd.github+json", maxResponseBodyBytes)
}

// getWithAccept issues a GET request and returns the response body, capped
// at maxBytes. The body is read with an io.LimitReader set to maxBytes+1 so
// we can tell a body that's exactly at the limit apart from one that
// overflows it; if the read body exceeds maxBytes, that's reported as an
// error instead of being silently truncated and returned.
func (c *Client) getWithAccept(ctx context.Context, path, accept string, maxBytes int64) ([]byte, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, c.baseURL+path, nil)
	if err != nil {
		return nil, err
	}
	req.Header.Set("Authorization", "Bearer "+c.token)
	req.Header.Set("Accept", accept)
	req.Header.Set("X-GitHub-Api-Version", "2022-11-28")

	resp, err := c.httpClient.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()

	body, err := io.ReadAll(io.LimitReader(resp.Body, maxBytes+1))
	if err != nil {
		return nil, err
	}
	if int64(len(body)) > maxBytes {
		return nil, fmt.Errorf("github: response body for %s exceeds %d byte limit", path, maxBytes)
	}

	if resp.StatusCode >= 400 {
		var msg struct {
			Message string `json:"message"`
		}
		if json.Unmarshal(body, &msg) == nil && msg.Message != "" {
			return nil, &Error{StatusCode: resp.StatusCode, Message: msg.Message, Headers: resp.Header}
		}
		return nil, &Error{StatusCode: resp.StatusCode, Message: string(body), Headers: resp.Header}
	}
	return body, nil
}

// tryGet fetches path and unmarshals into dst; returns false on any error.
func (c *Client) tryGet(ctx context.Context, path string, dst any) bool {
	data, err := c.get(ctx, path)
	if err != nil {
		return false
	}
	return json.Unmarshal(data, dst) == nil
}

// GetRateLimit returns the core rate-limit block.
func (c *Client) GetRateLimit(ctx context.Context) (*model.RateLimit, error) {
	data, err := c.get(ctx, "/rate_limit")
	if err != nil {
		return nil, err
	}
	var resp struct {
		Resources struct {
			Core model.RateLimit `json:"core"`
		} `json:"resources"`
	}
	if err := json.Unmarshal(data, &resp); err != nil {
		return nil, err
	}
	return &resp.Resources.Core, nil
}

// GetUserActivity aggregates a user's profile, events, and repo stats.
func (c *Client) GetUserActivity(ctx context.Context, username string) (*model.UserActivity, error) {
	type ghUser struct {
		Login       string  `json:"login"`
		Name        *string `json:"name"`
		Bio         *string `json:"bio"`
		Location    *string `json:"location"`
		Company     *string `json:"company"`
		Blog        string  `json:"blog"`
		CreatedAt   string  `json:"created_at"`
		PublicRepos int     `json:"public_repos"`
		Followers   int     `json:"followers"`
		Following   int     `json:"following"`
	}
	type ghEvent struct {
		Type string `json:"type"`
	}
	type ghRepo struct {
		Name            string  `json:"name"`
		FullName        string  `json:"full_name"`
		StargazersCount int     `json:"stargazers_count"`
		Language        *string `json:"language"`
		Fork            bool    `json:"fork"`
		UpdatedAt       string  `json:"updated_at"`
	}

	var (
		user         ghUser
		events       []ghEvent
		repos        []ghRepo
		reposPartial bool
		userErr      error
		eventsErr    error
		wg           sync.WaitGroup
	)

	wg.Add(3)
	go func() {
		defer wg.Done()
		data, err := c.get(ctx, "/users/"+username)
		if err != nil {
			userErr = err
			return
		}
		userErr = json.Unmarshal(data, &user)
	}()
	go func() {
		defer wg.Done()
		data, err := c.get(ctx, "/users/"+username+"/events/public")
		if err != nil {
			eventsErr = err
			return
		}
		eventsErr = json.Unmarshal(data, &events)
	}()
	go func() {
		defer wg.Done()
		repos, reposPartial = paginateReposTolerant[ghRepo](ctx, c, "/users/"+username+"/repos")
	}()
	wg.Wait()

	if userErr != nil {
		return nil, userErr
	}
	if eventsErr != nil {
		return nil, eventsErr
	}
	if reposPartial {
		log.Printf("GetUserActivity(%s): partial data, repo pagination failed", username)
	}

	eventCounts := map[string]int{}
	for _, e := range events {
		t := e.Type
		if t == "" {
			t = "Unknown"
		}
		eventCounts[t]++
	}

	langCounts := map[string]int{}
	totalStars := 0
	var recentForks []model.RecentFork
	for _, r := range repos {
		if !r.Fork {
			totalStars += r.StargazersCount
			if r.Language != nil && *r.Language != "" {
				langCounts[*r.Language]++
			}
		} else {
			recentForks = append(recentForks, model.RecentFork{
				Name:      r.Name,
				FullName:  r.FullName,
				Stars:     r.StargazersCount,
				UpdatedAt: r.UpdatedAt,
			})
		}
	}
	sort.Slice(recentForks, func(i, j int) bool {
		return recentForks[i].UpdatedAt > recentForks[j].UpdatedAt
	})
	if len(recentForks) > 3 {
		recentForks = recentForks[:3]
	}

	repoLanguages := topN(langCounts, 8)

	var blog *string
	if user.Blog != "" {
		blog = &user.Blog
	}

	return &model.UserActivity{
		Username:      user.Login,
		Name:          user.Name,
		Bio:           user.Bio,
		Location:      user.Location,
		Company:       user.Company,
		Blog:          blog,
		CreatedAt:     &user.CreatedAt,
		PublicRepos:   user.PublicRepos,
		Followers:     user.Followers,
		Following:     user.Following,
		TotalStars:    totalStars,
		EventCounts:   eventCounts,
		TotalEvents:   len(events),
		RepoLanguages: repoLanguages,
		RecentForks:   orEmpty(recentForks),
		Partial:       reposPartial,
	}, nil
}

// GetRepo returns structured data for a repository.
func (c *Client) GetRepo(ctx context.Context, username, repo string) (*model.RepoInfo, error) {
	type ghRepo struct {
		Owner struct {
			Login string `json:"login"`
		} `json:"owner"`
		Name            string  `json:"name"`
		FullName        string  `json:"full_name"`
		Description     *string `json:"description"`
		StargazersCount int     `json:"stargazers_count"`
		ForksCount      int     `json:"forks_count"`
		OpenIssuesCount int     `json:"open_issues_count"`
		Language        *string `json:"language"`
		License         *struct {
			SPDXID string `json:"spdx_id"`
			Name   string `json:"name"`
		} `json:"license"`
		Topics    []string `json:"topics"`
		UpdatedAt string   `json:"updated_at"`
	}

	data, err := c.get(ctx, fmt.Sprintf("/repos/%s/%s", username, repo))
	if err != nil {
		return nil, err
	}
	var r ghRepo
	if err := json.Unmarshal(data, &r); err != nil {
		return nil, err
	}

	base := fmt.Sprintf("/repos/%s/%s", username, repo)

	type ghContributor struct {
		Login         string `json:"login"`
		Contributions int    `json:"contributions"`
		AvatarURL     string `json:"avatar_url"`
	}
	type ghRelease struct {
		TagName     string `json:"tag_name"`
		PublishedAt string `json:"published_at"`
	}
	type ghParticipation struct {
		All []int `json:"all"`
	}

	var (
		rawContribs   []ghContributor
		languages     map[string]int
		openPRs       []json.RawMessage
		release       ghRelease
		participation ghParticipation
		okContribs    bool
		okLanguages   bool
		okOpenPRs     bool
		wg            sync.WaitGroup
	)

	wg.Add(5)
	go func() { defer wg.Done(); okContribs = c.tryGet(ctx, base+"/contributors?per_page=5", &rawContribs) }()
	go func() { defer wg.Done(); okLanguages = c.tryGet(ctx, base+"/languages", &languages) }()
	go func() { defer wg.Done(); okOpenPRs = c.tryGet(ctx, base+"/pulls?state=open&per_page=100", &openPRs) }()
	go func() { defer wg.Done(); c.tryGet(ctx, base+"/releases/latest", &release) }()
	go func() { defer wg.Done(); c.tryGet(ctx, base+"/stats/participation", &participation) }()
	wg.Wait()

	// releases/latest and stats/participation are excluded from partial
	// detection: GitHub legitimately 404s the former for repos with no
	// releases, and the latter can return an empty body while GitHub computes
	// it — tryGet returning false there is an expected state, not evidence of
	// a degraded fetch.
	partial := !okContribs || !okLanguages || !okOpenPRs
	if partial {
		log.Printf(
			"GetRepo(%s/%s): partial data, contributors=%v languages=%v open_prs=%v",
			username, repo, okContribs, okLanguages, okOpenPRs,
		)
	}

	contributors := make([]model.Contributor, 0, len(rawContribs))
	for _, c := range rawContribs {
		contributors = append(contributors, model.Contributor{
			Username:      c.Login,
			Contributions: c.Contributions,
			AvatarURL:     c.AvatarURL,
		})
	}

	openPRCount := len(openPRs)

	var latestRelease, latestReleaseAt *string
	if release.TagName != "" {
		latestRelease = &release.TagName
		latestReleaseAt = &release.PublishedAt
	}

	var commitsLast30d *int
	if len(participation.All) >= 4 {
		sum := 0
		for _, v := range participation.All[len(participation.All)-4:] {
			sum += v
		}
		commitsLast30d = &sum
	}

	var licenseStr *string
	if r.License != nil {
		s := r.License.SPDXID
		if s == "" {
			s = r.License.Name
		}
		if s != "" {
			licenseStr = &s
		}
	}

	if languages == nil {
		languages = map[string]int{}
	}

	return &model.RepoInfo{
		Owner:           r.Owner.Login,
		Name:            r.Name,
		FullName:        r.FullName,
		Description:     r.Description,
		Stars:           r.StargazersCount,
		Forks:           r.ForksCount,
		OpenIssues:      r.OpenIssuesCount,
		OpenPRCount:     openPRCount,
		Language:        r.Language,
		License:         licenseStr,
		Topics:          orEmpty(r.Topics),
		UpdatedAt:       r.UpdatedAt,
		Contributors:    contributors,
		Languages:       languages,
		LatestRelease:   latestRelease,
		LatestReleaseAt: latestReleaseAt,
		CommitsLast30d:  commitsLast30d,
		Partial:         partial,
	}, nil
}

// GetPR returns structured data for a pull request.
func (c *Client) GetPR(ctx context.Context, username, repo string, number int) (*model.PRInfo, error) {
	type ghPR struct {
		Number int    `json:"number"`
		Title  string `json:"title"`
		State  string `json:"state"`
		User   struct {
			Login string `json:"login"`
		} `json:"user"`
		Base struct {
			Ref string `json:"ref"`
		} `json:"base"`
		Head struct {
			Ref string `json:"ref"`
		} `json:"head"`
		Additions      int     `json:"additions"`
		Deletions      int     `json:"deletions"`
		ChangedFiles   int     `json:"changed_files"`
		Comments       int     `json:"comments"`
		ReviewComments int     `json:"review_comments"`
		CreatedAt      string  `json:"created_at"`
		MergedAt       *string `json:"merged_at"`
	}
	type ghReview struct {
		User struct {
			Login string `json:"login"`
		} `json:"user"`
		SubmittedAt string `json:"submitted_at"`
	}
	type ghFile struct {
		Filename  string `json:"filename"`
		Additions int    `json:"additions"`
		Deletions int    `json:"deletions"`
	}

	base := fmt.Sprintf("/repos/%s/%s/pulls/%d", username, repo, number)

	var (
		prData    []byte
		reviews   []ghReview
		files     []ghFile
		prErr     error
		okReviews bool
		okFiles   bool
		wg        sync.WaitGroup
	)
	wg.Add(3)
	go func() { defer wg.Done(); prData, prErr = c.get(ctx, base) }()
	go func() { defer wg.Done(); okReviews = c.tryGet(ctx, base+"/reviews", &reviews) }()
	go func() { defer wg.Done(); okFiles = c.tryGet(ctx, base+"/files?per_page=30", &files) }()
	wg.Wait()

	if prErr != nil {
		return nil, prErr
	}

	partial := !okReviews || !okFiles
	if partial {
		log.Printf(
			"GetPR(%s/%s#%d): partial data, reviews=%v files=%v",
			username, repo, number, okReviews, okFiles,
		)
	}
	var pr ghPR
	if err := json.Unmarshal(prData, &pr); err != nil {
		return nil, err
	}

	reviewerSet := map[string]bool{}
	for _, rv := range reviews {
		if rv.User.Login != "" {
			reviewerSet[rv.User.Login] = true
		}
	}
	reviewers := make([]string, 0, len(reviewerSet))
	for u := range reviewerSet {
		reviewers = append(reviewers, u)
	}

	var reviewWaitHours *float64
	var earliest time.Time
	for _, rv := range reviews {
		if rv.SubmittedAt == "" {
			continue
		}
		t, err := time.Parse(time.RFC3339, rv.SubmittedAt)
		if err != nil {
			continue
		}
		if earliest.IsZero() || t.Before(earliest) {
			earliest = t
		}
	}
	if !earliest.IsZero() {
		created, err := time.Parse(time.RFC3339, pr.CreatedAt)
		if err == nil {
			h := math.Round(earliest.Sub(created).Hours()*10) / 10
			reviewWaitHours = &h
		}
	}

	changedFilesDetail := make([]model.ChangedFile, 0, len(files))
	for _, f := range files {
		changedFilesDetail = append(changedFilesDetail, model.ChangedFile{
			Filename:  f.Filename,
			Additions: f.Additions,
			Deletions: f.Deletions,
		})
	}

	state := pr.State
	if pr.MergedAt != nil {
		state = "merged"
	}

	return &model.PRInfo{
		Number:             pr.Number,
		Title:              pr.Title,
		State:              state,
		Author:             pr.User.Login,
		Base:               pr.Base.Ref,
		Head:               pr.Head.Ref,
		Additions:          pr.Additions,
		Deletions:          pr.Deletions,
		ChangedFiles:       pr.ChangedFiles,
		Comments:           pr.Comments,
		ReviewComments:     pr.ReviewComments,
		Reviewers:          reviewers,
		ReviewWaitHours:    reviewWaitHours,
		ChangedFilesDetail: changedFilesDetail,
		CreatedAt:          pr.CreatedAt,
		MergedAt:           pr.MergedAt,
		Partial:            partial,
	}, nil
}

// GetPRDiff returns the raw unified diff for a pull request.
func (c *Client) GetPRDiff(ctx context.Context, username, repo string, number int) (string, error) {
	path := fmt.Sprintf("/repos/%s/%s/pulls/%d", username, repo, number)
	data, err := c.getWithAccept(ctx, path, "application/vnd.github.v3.diff", maxDiffBodyBytes)
	if err != nil {
		return "", err
	}
	return string(data), nil
}

// GetIssue returns structured data for an issue.
func (c *Client) GetIssue(ctx context.Context, username, repo string, number int) (*model.IssueInfo, error) {
	type ghIssue struct {
		Number int    `json:"number"`
		Title  string `json:"title"`
		State  string `json:"state"`
		User   struct {
			Login string `json:"login"`
		} `json:"user"`
		Labels []struct {
			Name string `json:"name"`
		} `json:"labels"`
		Assignees []struct {
			Login string `json:"login"`
		} `json:"assignees"`
		Comments  int     `json:"comments"`
		CreatedAt string  `json:"created_at"`
		ClosedAt  *string `json:"closed_at"`
	}
	type ghTimelineEvent struct {
		Event  string `json:"event"`
		Source struct {
			Issue struct {
				Number      int `json:"number"`
				PullRequest any `json:"pull_request"`
				Repository  struct {
					FullName string `json:"full_name"`
				} `json:"repository"`
			} `json:"issue"`
		} `json:"source"`
	}

	base := fmt.Sprintf("/repos/%s/%s/issues/%d", username, repo, number)

	data, err := c.get(ctx, base)
	if err != nil {
		return nil, err
	}
	var issue ghIssue
	if err := json.Unmarshal(data, &issue); err != nil {
		return nil, err
	}

	var timeline []ghTimelineEvent
	okTimeline := c.tryGet(ctx, base+"/timeline?per_page=100", &timeline)
	partial := !okTimeline
	if partial {
		log.Printf("GetIssue(%s/%s#%d): partial data, failed sub-fetch: timeline", username, repo, number)
	}

	relatedSet := map[int]bool{}
	for _, e := range timeline {
		if e.Event == "cross-referenced" && e.Source.Issue.PullRequest != nil &&
			strings.EqualFold(e.Source.Issue.Repository.FullName, username+"/"+repo) {
			relatedSet[e.Source.Issue.Number] = true
		}
	}
	relatedPRs := make([]int, 0, len(relatedSet))
	for n := range relatedSet {
		relatedPRs = append(relatedPRs, n)
	}

	labels := make([]string, 0, len(issue.Labels))
	for _, l := range issue.Labels {
		labels = append(labels, l.Name)
	}
	assignees := make([]string, 0, len(issue.Assignees))
	for _, a := range issue.Assignees {
		assignees = append(assignees, a.Login)
	}

	return &model.IssueInfo{
		Number:     issue.Number,
		Title:      issue.Title,
		State:      issue.State,
		Author:     issue.User.Login,
		Labels:     labels,
		Assignees:  assignees,
		Comments:   issue.Comments,
		RelatedPRs: relatedPRs,
		CreatedAt:  issue.CreatedAt,
		ClosedAt:   issue.ClosedAt,
		Partial:    partial,
	}, nil
}

// GetUserReposSummary aggregates a user's repos.
func (c *Client) GetUserReposSummary(ctx context.Context, username string, excludeForks bool) (*model.CrossRepoSummary, error) {
	data, truncated, err := c.aggregateRepoList(ctx, "/users/"+username+"/repos", excludeForks)
	if err != nil {
		return nil, err
	}
	data.Owner = username
	data.OwnerType = "user"
	data.Truncated = truncated
	return data, nil
}

// GetOrgReposSummary aggregates an org's repos.
func (c *Client) GetOrgReposSummary(ctx context.Context, org string, excludeForks bool) (*model.CrossRepoSummary, error) {
	data, truncated, err := c.aggregateRepoList(ctx, "/orgs/"+org+"/repos", excludeForks)
	if err != nil {
		return nil, err
	}
	data.Owner = org
	data.OwnerType = "org"
	data.Truncated = truncated
	return data, nil
}

func (c *Client) aggregateRepoList(ctx context.Context, basePath string, excludeForks bool) (*model.CrossRepoSummary, bool, error) {
	type ghRepo struct {
		StargazersCount int     `json:"stargazers_count"`
		ForksCount      int     `json:"forks_count"`
		Language        *string `json:"language"`
		Fork            bool    `json:"fork"`
	}

	var allRepos []ghRepo
	truncated := false

	sep := "?"
	if strings.Contains(basePath, "?") {
		sep = "&"
	}

	for page := 1; page <= reposMaxPages; page++ {
		path := fmt.Sprintf("%s%sper_page=%d&page=%d", basePath, sep, reposPageSize, page)
		data, err := c.get(ctx, path)
		if err != nil {
			return nil, false, err
		}
		var batch []ghRepo
		if err := json.Unmarshal(data, &batch); err != nil {
			return nil, false, err
		}
		if len(batch) == 0 {
			break
		}
		allRepos = append(allRepos, batch...)
		if len(batch) < reposPageSize {
			break
		}
		if page == reposMaxPages {
			truncated = true
		}
	}

	if excludeForks {
		filtered := allRepos[:0]
		for _, r := range allRepos {
			if !r.Fork {
				filtered = append(filtered, r)
			}
		}
		allRepos = filtered
	}

	langCounts := map[string]int{}
	totalStars, totalForks := 0, 0
	for _, r := range allRepos {
		totalStars += r.StargazersCount
		totalForks += r.ForksCount
		if r.Language != nil && *r.Language != "" {
			langCounts[*r.Language]++
		}
	}

	return &model.CrossRepoSummary{
		RepoCount:            len(allRepos),
		TotalStars:           totalStars,
		TotalForks:           totalForks,
		LanguageDistribution: langCounts,
		ForksExcluded:        excludeForks,
	}, truncated, nil
}

// paginateReposTolerant paginates a repos-list endpoint (e.g.
// "/users/{name}/repos") the same way aggregateRepoList does, but treats a
// failed page fetch as a sub-fetch failure rather than a hard error: it
// returns whatever repos were gathered before the failure plus partial=true,
// mirroring the Python client's _get_all_user_repos/_try_get_json behavior.
// Used by GetUserActivity, where repos are a best-effort enrichment of the
// user profile rather than the primary resource.
func paginateReposTolerant[T any](ctx context.Context, c *Client, basePath string) ([]T, bool) {
	var all []T
	sep := "?"
	if strings.Contains(basePath, "?") {
		sep = "&"
	}
	for page := 1; page <= reposMaxPages; page++ {
		path := fmt.Sprintf("%s%sper_page=%d&page=%d", basePath, sep, reposPageSize, page)
		var batch []T
		if !c.tryGet(ctx, path, &batch) {
			return all, true
		}
		if len(batch) == 0 {
			break
		}
		all = append(all, batch...)
		if len(batch) < reposPageSize {
			break
		}
	}
	return all, false
}

// topN returns the top n entries from counts sorted by value descending.
func topN(counts map[string]int, n int) map[string]int {
	type kv struct {
		k string
		v int
	}
	pairs := make([]kv, 0, len(counts))
	for k, v := range counts {
		pairs = append(pairs, kv{k, v})
	}
	sort.Slice(pairs, func(i, j int) bool { return pairs[i].v > pairs[j].v })
	result := make(map[string]int, n)
	for i, p := range pairs {
		if i >= n {
			break
		}
		result[p.k] = p.v
	}
	return result
}

// orEmpty returns s if non-nil, otherwise an empty slice.
func orEmpty[T any](s []T) []T {
	if s == nil {
		return []T{}
	}
	return s
}
