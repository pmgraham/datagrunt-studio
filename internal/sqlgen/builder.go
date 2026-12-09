package sqlgen

import (
	"fmt"
	"strconv"
	"strings"
)

// ValidCastTypes enumerates the DuckDB target types allowed in UI casts.
var ValidCastTypes = []string{
	"VARCHAR",
	"INTEGER",
	"BIGINT",
	"DOUBLE",
	"BOOLEAN",
	"DATE",
	"TIMESTAMP",
}

var validCastSet = map[string]bool{
	"VARCHAR":   true,
	"INTEGER":   true,
	"BIGINT":    true,
	"DOUBLE":    true,
	"BOOLEAN":   true,
	"DATE":      true,
	"TIMESTAMP": true,
}

var validJoinMap = map[string]string{
	"inner": "INNER JOIN",
	"left":  "LEFT JOIN",
	"right": "RIGHT JOIN",
	"outer": "FULL OUTER JOIN",
}

// CleanStep represents one composable tabular cleaning step.
type CleanStep struct {
	Op       string // drop_null, fill_null, rename, cast, trim, deduplicate
	Column   string
	Value    string
	NewName  string
	CastType string
}

// JoinSpec describes a two-table visual join.
type JoinSpec struct {
	LeftTable  string
	RightTable string
	JoinType   string // inner, left, right, outer
	LeftKey    string
	RightKey   string
}

// reservedKeywords contains SQL keywords that require double-quoting as identifiers.
var reservedKeywords = map[string]bool{
	"ALL": true, "ALTER": true, "AND": true, "AS": true, "ASC": true,
	"BETWEEN": true, "BY": true, "CASE": true, "CAST": true, "CHECK": true,
	"COLUMN": true, "CONSTRAINT": true, "CREATE": true, "CROSS": true,
	"DEFAULT": true, "DELETE": true, "DESC": true, "DISTINCT": true, "DROP": true,
	"ELSE": true, "END": true, "EXCEPT": true, "EXISTS": true, "FALSE": true,
	"FOREIGN": true, "FROM": true, "FULL": true, "GROUP": true, "HAVING": true,
	"IN": true, "INDEX": true, "INNER": true, "INSERT": true, "INTERSECT": true,
	"INTO": true, "IS": true, "JOIN": true, "LEFT": true, "LIKE": true,
	"LIMIT": true, "NATURAL": true, "NOT": true, "NULL": true, "OFFSET": true,
	"ON": true, "OR": true, "ORDER": true, "OUTER": true, "PRIMARY": true,
	"REFERENCES": true, "RIGHT": true, "SELECT": true, "SET": true, "TABLE": true,
	"THEN": true, "TRUE": true, "UNION": true, "UNIQUE": true, "UPDATE": true,
	"USING": true, "VALUES": true, "WHEN": true, "WHERE": true, "WINDOW": true,
	"WITH": true,
}

func needsQuoting(ident string) bool {
	if ident == "" {
		return true
	}
	if reservedKeywords[strings.ToUpper(ident)] {
		return true
	}
	for i := 0; i < len(ident); i++ {
		c := ident[i]
		isLetter := (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || c == '_'
		isDigit := c >= '0' && c <= '9'
		if i == 0 && !isLetter {
			return true
		}
		if !isLetter && !isDigit {
			return true
		}
	}
	return false
}

func formatIdentPart(part string) string {
	if !needsQuoting(part) {
		return part
	}
	return `"` + strings.ReplaceAll(part, `"`, `""`) + `"`
}

// QuoteIdent formats a DuckDB identifier (splitting schema.table segments),
// leaving clean identifiers unquoted and double-quoting only when required.
func QuoteIdent(name string) string {
	parts := strings.Split(name, ".")
	for i, p := range parts {
		parts[i] = formatIdentPart(p)
	}
	return strings.Join(parts, ".")
}

// QuoteCol formats a single column name verbatim without dot-splitting,
// leaving clean identifiers unquoted and double-quoting only when required.
func QuoteCol(name string) string {
	return formatIdentPart(name)
}

// QuoteStringLiteral safely escapes a SQL string literal.
func QuoteStringLiteral(val string) string {
	return "'" + strings.ReplaceAll(val, "'", "''") + "'"
}

// BuildCleanSQL compiles a chain of CleanSteps into a single DuckDB CTE query.
func BuildCleanSQL(table string, steps []CleanStep, colTypes map[string]string) (string, error) {
	if strings.TrimSpace(table) == "" {
		return "", fmt.Errorf("table name is required")
	}
	if len(steps) == 0 {
		return fmt.Sprintf("SELECT *\nFROM %s", QuoteIdent(table)), nil
	}

	var ctes []string
	prev := QuoteIdent(table)
	for i, step := range steps {
		expr, err := buildSingleClean(prev, step, colTypes)
		if err != nil {
			return "", fmt.Errorf("step %d: %w", i+1, err)
		}
		if len(steps) == 1 {
			return expr, nil
		}
		alias := fmt.Sprintf("_step_%d", i+1)
		indented := "  " + strings.ReplaceAll(expr, "\n", "\n  ")
		ctes = append(ctes, fmt.Sprintf("%s AS (\n%s\n)", alias, indented))
		prev = alias
	}
	return fmt.Sprintf("WITH %s\nSELECT *\nFROM %s", strings.Join(ctes, ",\n"), prev), nil
}

func buildSingleClean(source string, step CleanStep, colTypes map[string]string) (string, error) {
	switch step.Op {
	case "drop_null":
		if strings.TrimSpace(step.Column) == "" {
			return "", fmt.Errorf("drop_null requires a column")
		}
		c := QuoteCol(step.Column)
		return fmt.Sprintf("SELECT *\nFROM %s\nWHERE %s IS NOT NULL\n  AND TRIM(CAST(%s AS VARCHAR)) <> ''", source, c, c), nil

	case "fill_null":
		if strings.TrimSpace(step.Column) == "" {
			return "", fmt.Errorf("fill_null requires a column")
		}
		c := QuoteCol(step.Column)
		lit := formatLiteral(step.Value, colTypes[step.Column])
		return fmt.Sprintf("SELECT *\n  REPLACE (COALESCE(%s, %s) AS %s)\nFROM %s", c, lit, c, source), nil

	case "trim":
		if strings.TrimSpace(step.Column) == "" {
			return "", fmt.Errorf("trim requires a column")
		}
		c := QuoteCol(step.Column)
		return fmt.Sprintf("SELECT *\n  REPLACE (TRIM(CAST(%s AS VARCHAR)) AS %s)\nFROM %s", c, c, source), nil

	case "rename":
		if strings.TrimSpace(step.Column) == "" || strings.TrimSpace(step.NewName) == "" {
			return "", fmt.Errorf("rename requires both column and new name")
		}
		return fmt.Sprintf("SELECT *\n  RENAME (%s AS %s)\nFROM %s", QuoteCol(step.Column), QuoteCol(step.NewName), source), nil

	case "cast":
		if strings.TrimSpace(step.Column) == "" {
			return "", fmt.Errorf("cast requires a column")
		}
		target := strings.ToUpper(strings.TrimSpace(step.CastType))
		if !validCastSet[target] {
			return "", fmt.Errorf("unsupported cast type %q", step.CastType)
		}
		c := QuoteCol(step.Column)
		return fmt.Sprintf("SELECT *\n  REPLACE (TRY_CAST(%s AS %s) AS %s)\nFROM %s", c, target, c, source), nil

	case "deduplicate":
		return fmt.Sprintf("SELECT DISTINCT *\nFROM %s", source), nil

	default:
		return "", fmt.Errorf("unsupported clean operation %q", step.Op)
	}
}

func formatLiteral(val, colType string) string {
	upper := strings.ToUpper(colType)
	isNumeric := strings.Contains(upper, "INT") ||
		strings.Contains(upper, "DOUBLE") ||
		strings.Contains(upper, "FLOAT") ||
		strings.Contains(upper, "DECIMAL") ||
		strings.Contains(upper, "NUMERIC")
	if isNumeric {
		if _, err := strconv.ParseFloat(strings.TrimSpace(val), 64); err == nil {
			return strings.TrimSpace(val)
		}
	}
	return QuoteStringLiteral(val)
}

// BuildJoinSQL generates a DuckDB JOIN query from validated JoinSpec inputs.
func BuildJoinSQL(spec JoinSpec) (string, error) {
	if strings.TrimSpace(spec.LeftTable) == "" || strings.TrimSpace(spec.RightTable) == "" {
		return "", fmt.Errorf("both left and right tables are required")
	}
	if strings.TrimSpace(spec.LeftKey) == "" || strings.TrimSpace(spec.RightKey) == "" {
		return "", fmt.Errorf("both join key columns are required")
	}
	joinClause, ok := validJoinMap[strings.ToLower(strings.TrimSpace(spec.JoinType))]
	if !ok {
		return "", fmt.Errorf("unsupported join type %q", spec.JoinType)
	}
	return fmt.Sprintf(
		"SELECT\n  l.*,\n  r.*\nFROM %s AS l\n%s %s AS r\n  ON l.%s = r.%s",
		QuoteIdent(spec.LeftTable),
		joinClause,
		QuoteIdent(spec.RightTable),
		QuoteCol(spec.LeftKey),
		QuoteCol(spec.RightKey),
	), nil
}
