package security

import (
	"bytes"
	"fmt"
	"path/filepath"
	"strings"
	"unicode"
)

var allowedExtensions = map[string]bool{
	".csv":     true,
	".tsv":     true,
	".xlsx":    true,
	".xls":     true,
	".parquet": true,
}

var (
	zipMagic     = []byte{0x50, 0x4B, 0x03, 0x04}
	zipEmpty     = []byte{0x50, 0x4B, 0x05, 0x06}
	ole2Magic    = []byte{0xD0, 0xCF, 0x11, 0xE0, 0xA1, 0xB1, 0x1A, 0xE1}
	parquetMagic = []byte("PAR1")
	disallowed   = [][]byte{
		{0x7F, 'E', 'L', 'F'}, // ELF binary
		{'M', 'Z'},            // PE/EXE binary
		{'%', 'P', 'D', 'F'},  // PDF
		{0x89, 'P', 'N', 'G'}, // PNG
	}
)

// SanitizeFilename strips directory components, traversal sequences, quotes,
// and control characters.
func SanitizeFilename(raw string) string {
	// Normalize both POSIX and Windows separators before taking basename.
	replaced := strings.ReplaceAll(raw, "\\", "/")
	base := filepath.Base(replaced)
	cleaned := strings.Map(func(r rune) rune {
		if r == '"' || r == '\'' || r < 0x20 || r == 0x7f || unicode.IsControl(r) {
			return -1
		}
		return r
	}, base)
	cleaned = strings.TrimSpace(cleaned)
	if cleaned == "" || cleaned == "." || cleaned == ".." || cleaned == "/" {
		return "upload.csv"
	}
	return cleaned
}

// ValidateUploadExtension checks that the sanitized filename uses an allowed tabular extension.
func ValidateUploadExtension(filename string) error {
	clean := SanitizeFilename(filename)
	ext := strings.ToLower(filepath.Ext(clean))
	if !allowedExtensions[ext] {
		return fmt.Errorf("unsupported file extension %q (allowed: .csv, .tsv, .xlsx, .xls, .parquet)", ext)
	}
	return nil
}

// ValidateUpload verifies extension allow-list and content magic bytes.
//
// TODO(security): Antivirus/malware scanning and active-content CDR are omitted for
// single-user local loopback uploads; add a sandboxed scanner if multi-user uploads
// are introduced.
func ValidateUpload(filename string, head []byte) error {
	if err := ValidateUploadExtension(filename); err != nil {
		return err
	}
	clean := SanitizeFilename(filename)
	ext := strings.ToLower(filepath.Ext(clean))
	if len(head) == 0 {
		return fmt.Errorf("file %q is empty", clean)
	}

	switch ext {
	case ".parquet":
		if !bytes.HasPrefix(head, parquetMagic) {
			return fmt.Errorf("file %q does not have a valid Parquet header", clean)
		}
	case ".xlsx":
		if !bytes.HasPrefix(head, zipMagic) && !bytes.HasPrefix(head, zipEmpty) {
			return fmt.Errorf("file %q does not have a valid XLSX archive header", clean)
		}
	case ".xls":
		if !bytes.HasPrefix(head, ole2Magic) {
			return fmt.Errorf("file %q does not have a valid XLS workbook header", clean)
		}
	case ".csv", ".tsv":
		if bytes.IndexByte(head, 0x00) >= 0 {
			return fmt.Errorf("file %q appears to be binary, not delimited text", clean)
		}
		for _, sig := range disallowed {
			if bytes.HasPrefix(head, sig) {
				return fmt.Errorf("file %q content does not match delimited text", clean)
			}
		}
	}
	return nil
}

var pdfMagic = []byte("%PDF-")

// ValidatePDFUpload verifies that an uploaded file is a non-empty .pdf with %PDF- magic bytes.
//
// TODO(security): Antivirus/malware scanning and active-content CDR are omitted for
// single-user local loopback uploads; add a sandboxed scanner if multi-user uploads
// are introduced.
func ValidatePDFUpload(filename string, head []byte) error {
	clean := SanitizeFilename(filename)
	ext := strings.ToLower(filepath.Ext(clean))
	if ext != ".pdf" {
		return fmt.Errorf("unsupported file extension %q (allowed: .pdf)", ext)
	}
	if len(head) == 0 {
		return fmt.Errorf("file %q is empty", clean)
	}
	if !bytes.HasPrefix(head, pdfMagic) {
		return fmt.Errorf("file %q does not have a valid PDF header", clean)
	}
	return nil
}
