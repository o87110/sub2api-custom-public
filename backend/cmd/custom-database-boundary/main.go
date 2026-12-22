package main

import (
	"bufio"
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"flag"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"sort"
	"strings"

	"github.com/Wei-Shaw/sub2api/internal/custom/databaseboundary"
)

const absentBlob = "@absent"

var databaseWritePattern = regexp.MustCompile(
	`(?i)(^|[^[:alnum:]_])(ALTER|CALL|COMMENT|COPY|CREATE|DELETE|DO|DROP|GRANT|INSERT|MERGE|REVOKE|TRUNCATE|UPDATE)([^[:alnum:]_]|$)`,
)

type change struct {
	Status          string
	Path            string
	BaseBlob        string
	TargetBlob      string
	Kind            string
	BaseSemantics   databaseboundary.Semantics
	TargetSemantics databaseboundary.Semantics
}

func (c change) line() string {
	return strings.Join([]string{
		c.Status,
		c.Path,
		c.BaseBlob,
		c.TargetBlob,
		c.Kind,
		c.BaseSemantics.Digest(),
		c.TargetSemantics.Digest(),
		c.digest(),
	}, "\t")
}

func (c change) digest() string {
	body := strings.Join([]string{
		c.Status,
		c.Path,
		c.BaseBlob,
		c.TargetBlob,
		c.Kind,
		strings.Join(c.BaseSemantics.Lines(), "\n"),
		strings.Join(c.TargetSemantics.Lines(), "\n"),
	}, "\x00")
	sum := sha256.Sum256([]byte(body))
	return hex.EncodeToString(sum[:])
}

type exception struct {
	Path           string
	BaseCommit     string
	BaseBlob       string
	TargetBlob     string
	SemanticDigest string
	ChangeDigest   string
}

func main() {
	var (
		repository     = flag.String("repo", "", "repository root")
		baseObject     = flag.String("base", "", "base commit or tree")
		targetObject   = flag.String("target", "", "target tree")
		mode           = flag.String("mode", "final", "final or report")
		baselineCommit = flag.String("baseline-commit", "", "explicit baseline commit for final mode")
		exceptionsPath = flag.String("exceptions", "", "exact final-mode exceptions TSV")
		manifestPath   = flag.String("manifest", "", "write normalized manifest to this path")
	)
	flag.Parse()

	if *repository == "" || *baseObject == "" || *targetObject == "" {
		fatal(errors.New("--repo, --base, and --target are required"))
	}
	if *mode != "final" && *mode != "report" {
		fatal(fmt.Errorf("unsupported mode %q", *mode))
	}

	root, err := filepath.Abs(*repository)
	if err != nil {
		fatal(err)
	}
	changes, err := inspectChanges(root, *baseObject, *targetObject)
	if err != nil {
		fatal(err)
	}

	lines := make([]string, 0, len(changes))
	for _, item := range changes {
		lines = append(lines, item.line())
	}
	sort.Strings(lines)
	manifest := strings.Join(lines, "\n")
	if manifest != "" {
		manifest += "\n"
	}
	if *manifestPath != "" {
		if err := os.WriteFile(*manifestPath, []byte(manifest), 0o600); err != nil {
			fatal(fmt.Errorf("write manifest: %w", err))
		}
	}

	fingerprint := sha256.Sum256([]byte(manifest))
	fmt.Printf("database_fingerprint=%s\n", hex.EncodeToString(fingerprint[:]))
	fmt.Printf("database_changed=%t\n", len(changes) > 0)

	if *mode == "report" {
		return
	}
	if *baselineCommit == "" || *exceptionsPath == "" {
		fatal(errors.New("final mode requires --baseline-commit and --exceptions"))
	}
	allowed, err := readExceptions(*exceptionsPath)
	if err != nil {
		fatal(err)
	}
	if err := enforceFinalBoundary(changes, allowed, *baselineCommit); err != nil {
		fatal(err)
	}
}

func inspectChanges(root, baseObject, targetObject string) ([]change, error) {
	// Raw diff already carries both complete object IDs. Avoid spawning two
	// rev-parse processes per path on Windows and in partial clones.
	output, err := git(root, "diff", "--raw", "--no-abbrev", "--no-renames", "-z", baseObject, targetObject, "--")
	if err != nil {
		return nil, err
	}
	fields := bytes.Split(output, []byte{0})
	if len(fields)%2 != 1 || len(fields[len(fields)-1]) != 0 {
		return nil, errors.New("malformed raw database diff")
	}
	var changes, sources []change
	for index := 0; index+1 < len(fields); index += 2 {
		meta := strings.Fields(string(fields[index]))
		path := string(fields[index+1])
		if len(meta) != 5 || path == "" || strings.ContainsAny(path, "\r\n\t") {
			return nil, errors.New("invalid database diff entry")
		}
		status := meta[4]
		if status != "A" && status != "M" && status != "D" {
			return nil, fmt.Errorf("unsupported Git status %q for %s", status, path)
		}
		if !isStructuralDatabasePath(path) && !strings.HasSuffix(path, ".go") {
			continue
		}
		item := change{Status: status, Path: path, BaseBlob: meta[2], TargetBlob: meta[3]}
		if status == "A" {
			item.BaseBlob = absentBlob
		}
		if status == "D" {
			item.TargetBlob = absentBlob
		}

		if isStructuralDatabasePath(path) {
			item.Kind = "structural"
			changes = append(changes, item)
			continue
		}
		// Non-structural test files exercise database behavior but never ship
		// in the server binary; their fixture SQL is outside the production
		// database boundary. Structural migration/schema tests remain covered
		// above.
		if strings.HasSuffix(strings.ToLower(path), "_test.go") {
			continue
		}
		sources = append(sources, item)
	}
	// Keep intermediate Git output bounded to a small group of source files.
	for len(sources) > 0 {
		n := min(len(sources), 16)
		batch := sources[:n]
		sources = sources[n:]
		if err := analyzeBatch(root, batch); err != nil {
			return nil, err
		}
		for _, item := range batch {
			if !equalSemantics(item.BaseSemantics, item.TargetSemantics) {
				item.Kind = "go-sql"
				changes = append(changes, item)
			}
		}
	}
	sort.Slice(changes, func(left, right int) bool {
		return changes[left].Path < changes[right].Path
	})
	return changes, nil
}

func enforceFinalBoundary(changes []change, allowed map[string]exception, baselineCommit string) error {
	seen := make(map[string]bool)
	for _, item := range changes {
		if len(item.TargetSemantics.Dynamic) > 0 {
			return fmt.Errorf("dynamic or unresolved SQL changed in %s", item.Path)
		}
		entry, ok := allowed[item.Path]
		if !ok {
			if item.Kind == "structural" {
				return fmt.Errorf("unapproved database structure change: %s", item.Path)
			}
			return fmt.Errorf("unapproved embedded SQL change: %s", item.Path)
		}
		if entry.BaseCommit != baselineCommit ||
			entry.BaseBlob != item.BaseBlob ||
			entry.TargetBlob != item.TargetBlob ||
			entry.SemanticDigest != item.TargetSemantics.Digest() ||
			entry.ChangeDigest != item.digest() {
			return fmt.Errorf("database exception fingerprint mismatch for %s", item.Path)
		}
		if item.Kind != "structural" {
			for _, statement := range item.TargetSemantics.Statements {
				upper := strings.ToUpper(strings.TrimSpace(statement))
				if !strings.HasPrefix(upper, "SELECT ") && !strings.HasPrefix(upper, "WITH ") {
					return fmt.Errorf("final database exception is not read-only in %s", item.Path)
				}
				if databaseWritePattern.MatchString(statement) {
					return fmt.Errorf("final database exception contains a write or DDL token in %s", item.Path)
				}
			}
		}
		seen[item.Path] = true
	}
	for path := range allowed {
		if !seen[path] {
			return fmt.Errorf("stale database exception has no matching semantic change: %s", path)
		}
	}
	return nil
}

func readExceptions(path string) (result map[string]exception, err error) {
	file, err := os.Open(path)
	if err != nil {
		return nil, fmt.Errorf("open database exceptions: %w", err)
	}
	defer func() {
		if closeErr := file.Close(); closeErr != nil && err == nil {
			result = nil
			err = fmt.Errorf("close database exceptions: %w", closeErr)
		}
	}()

	result = make(map[string]exception)
	scanner := bufio.NewScanner(file)
	lineNumber := 0
	for scanner.Scan() {
		lineNumber++
		line := scanner.Text()
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		fields := strings.Split(line, "\t")
		if len(fields) != 6 {
			return nil, fmt.Errorf("invalid database exception line %d", lineNumber)
		}
		entry := exception{
			Path:           fields[0],
			BaseCommit:     fields[1],
			BaseBlob:       fields[2],
			TargetBlob:     fields[3],
			SemanticDigest: fields[4],
			ChangeDigest:   fields[5],
		}
		if entry.Path == "" || result[entry.Path].Path != "" {
			return nil, fmt.Errorf("empty or duplicate database exception at line %d", lineNumber)
		}
		result[entry.Path] = entry
	}
	if err := scanner.Err(); err != nil {
		return nil, err
	}
	return result, nil
}

func isStructuralDatabasePath(path string) bool {
	normalized := strings.ReplaceAll(path, "\\", "/")
	if strings.HasPrefix(normalized, "backend/migrations/") ||
		strings.HasPrefix(normalized, "backend/ent/") ||
		strings.HasSuffix(strings.ToLower(normalized), ".sql") {
		return true
	}
	for _, segment := range strings.Split(strings.ToLower(normalized), "/") {
		if segment == "schema" || segment == "schemas" || segment == "database" {
			return true
		}
	}
	return false
}

func analyzeBatch(root string, batch []change) error {
	var input strings.Builder
	for _, item := range batch {
		for _, oid := range []string{item.BaseBlob, item.TargetBlob} {
			if oid != absentBlob {
				if _, err := input.WriteString(oid + "\n"); err != nil {
					return fmt.Errorf("prepare database Git object list: %w", err)
				}
			}
		}
	}
	cmd := exec.Command("git", "-C", root, "cat-file", "--batch")
	cmd.Stdin = strings.NewReader(input.String())
	output, err := cmd.Output()
	if err != nil {
		return fmt.Errorf("read database Git objects: %w", err)
	}
	return parseBatch(output, batch)
}

func parseBatch(output []byte, batch []change) error {
	buffer := bytes.NewBuffer(output)
	for i := range batch {
		item := &batch[i]
		for _, side := range []struct {
			oid       string
			semantics *databaseboundary.Semantics
		}{{item.BaseBlob, &item.BaseSemantics}, {item.TargetBlob, &item.TargetSemantics}} {
			if side.oid == absentBlob {
				continue
			}
			header, err := buffer.ReadString('\n')
			var oid, kind string
			var size int
			if err != nil {
				return fmt.Errorf("missing Git blob for %s: %w", item.Path, err)
			}
			if _, err := fmt.Sscanf(header, "%s %s %d", &oid, &kind, &size); err != nil ||
				oid != side.oid || kind != "blob" || size < 0 || size >= buffer.Len() {
				return fmt.Errorf("invalid Git blob for %s", item.Path)
			}
			source := buffer.Next(size)
			if sep, err := buffer.ReadByte(); err != nil || sep != '\n' {
				return fmt.Errorf("truncated Git blob for %s", item.Path)
			}
			*side.semantics, err = databaseboundary.AnalyzeGo(item.Path, source)
			if err != nil {
				return err
			}
		}
	}
	if buffer.Len() != 0 {
		return errors.New("unexpected trailing Git batch data")
	}
	return nil
}

func git(root string, arguments ...string) ([]byte, error) {
	command := exec.Command("git", append([]string{"-C", root}, arguments...)...)
	output, err := command.Output()
	if err == nil {
		return output, nil
	}
	var exitError *exec.ExitError
	if errors.As(err, &exitError) {
		return nil, fmt.Errorf("git %s: %s", strings.Join(arguments, " "), strings.TrimSpace(string(exitError.Stderr)))
	}
	return nil, fmt.Errorf("git %s: %w", strings.Join(arguments, " "), err)
}

func equalSemantics(left, right databaseboundary.Semantics) bool {
	return strings.Join(left.Lines(), "\n") == strings.Join(right.Lines(), "\n")
}

func fatal(err error) {
	fmt.Fprintln(os.Stderr, "ERROR:", err)
	os.Exit(1)
}
