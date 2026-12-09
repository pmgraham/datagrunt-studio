package sqlgen_test

import (
	"strings"
	"testing"

	"github.com/pmgraham/datagrunt-studio/internal/sqlgen"
)

func TestBuildCleanSQLQuotesIdentifiersAndValidatesCasts(t *testing.T) {
	sql, err := sqlgen.BuildCleanSQL(
		"imported.raw_sales",
		[]sqlgen.CleanStep{
			{Op: "drop_null", Column: `order "id"`},
			{Op: "fill_null", Column: "amount", Value: "0"},
			{Op: "cast", Column: "amount", CastType: "DOUBLE"},
		},
		map[string]string{"amount": "DOUBLE"},
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if !strings.Contains(sql, `"order ""id"""`) {
		t.Fatalf("expected double-quote escaping in SQL: %s", sql)
	}
	if !strings.Contains(sql, "FROM imported.raw_sales") {
		t.Fatalf("expected clean table identifier to remain unquoted: %s", sql)
	}
	if !strings.Contains(sql, "COALESCE(amount, 0)") {
		t.Fatalf("expected numeric literal and unquoted column for DOUBLE column: %s", sql)
	}
	if !strings.Contains(sql, "TRY_CAST(amount AS DOUBLE)") {
		t.Fatalf("expected TRY_CAST in SQL: %s", sql)
	}

	if _, err := sqlgen.BuildCleanSQL("t", []sqlgen.CleanStep{{Op: "cast", Column: "a", CastType: "DROP TABLE"}}, nil); err == nil {
		t.Fatal("expected invalid cast type to be rejected")
	}
}

func TestBuildJoinSQLAndPythonCodegen(t *testing.T) {
	joinSQL, err := sqlgen.BuildJoinSQL(sqlgen.JoinSpec{
		LeftTable:  "imported.raw_sales_data",
		RightTable: "imported.region_master",
		JoinType:   "left",
		LeftKey:    "region_id",
		RightKey:   "id",
	})
	if err != nil {
		t.Fatalf("unexpected join error: %v", err)
	}
	if !strings.Contains(joinSQL, "LEFT JOIN") {
		t.Fatalf("missing LEFT JOIN: %s", joinSQL)
	}

	py := sqlgen.BuildPythonSnippet([]sqlgen.DatasetRef{
		{Name: "raw_sales_data.csv", SourceType: "csv", ShortTable: "imported.raw_sales_data"},
		{Name: "q4_forecast.xlsx", SourceType: "excel", ShortTable: "imported.q4_forecast_Summary", Sheet: "Summary"},
	}, joinSQL)
	if !strings.Contains(py, "CSVReader") || !strings.Contains(py, "ExcelReader") {
		t.Fatalf("expected Datagrunt readers in python snippet:\n%s", py)
	}
}
