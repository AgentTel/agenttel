package fleet

import (
	"bytes"
	"compress/gzip"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"

	tracepb "go.opentelemetry.io/proto/otlp/trace/v1"
	"google.golang.org/protobuf/encoding/protojson"
	"google.golang.org/protobuf/proto"
)

var errNoSender = errors.New("no such sender")

// TracesData has the same fields, numbers and JSON names as ExportTraceServiceRequest (field 1, resource_spans), so
// its encodings are the export request's, with no gRPC code in the build.

// idKeys are the OTLP/JSON fields written as hex, not base64 (the OTLP spec's JSON Protobuf Encoding).
var idKeys = map[string]bool{"traceId": true, "spanId": true, "parentSpanId": true}

// Encode is one OTLP/HTTP export request: protobuf or OTLP JSON (hex ids, integer enums, lowerCamelCase keys),
// gzipped or not, with its headers and the ingest key.
func Encode(req *tracepb.TracesData, encoding string, gz bool, key string) (Batch, error) {
	if req == nil {
		return Batch{}, errors.New("no request")
	}
	var body []byte
	var err error
	headers := map[string]string{}
	switch encoding {
	case "protobuf":
		body, err = proto.MarshalOptions{Deterministic: true}.Marshal(req)
		headers["Content-Type"] = "application/x-protobuf"
	case "json":
		body, err = otlpJSON(req)
		headers["Content-Type"] = "application/json"
	default:
		return Batch{}, fmt.Errorf("encoding %q: protobuf or json", encoding)
	}
	if err != nil {
		return Batch{}, err
	}
	if gz {
		var buf bytes.Buffer
		w := gzip.NewWriter(&buf)
		if _, err := w.Write(body); err != nil {
			return Batch{}, err
		}
		if err := w.Close(); err != nil {
			return Batch{}, err
		}
		body = buf.Bytes()
		headers["Content-Encoding"] = "gzip"
	}
	if key != "" {
		headers[KeyHeader] = key
	}
	n := 0
	for _, rs := range req.ResourceSpans {
		for _, ss := range rs.ScopeSpans {
			n += len(ss.Spans)
		}
	}
	return Batch{Body: body, Headers: headers, Spans: n}, nil
}

// Decode reads a request Encode made.
func Decode(b Batch) (*tracepb.TracesData, error) {
	body := b.Body
	if b.Headers["Content-Encoding"] == "gzip" {
		r, err := gzip.NewReader(bytes.NewReader(body))
		if err != nil {
			return nil, err
		}
		if body, err = io.ReadAll(r); err != nil {
			return nil, err
		}
	}
	req := &tracepb.TracesData{}
	switch b.Headers["Content-Type"] {
	case "application/x-protobuf":
		return req, proto.Unmarshal(body, req)
	case "application/json":
		var doc any
		dec := json.NewDecoder(bytes.NewReader(body))
		dec.UseNumber()
		if err := dec.Decode(&doc); err != nil {
			return nil, err
		}
		if err := convertIDs(doc, func(s string) (string, error) {
			raw, err := hex.DecodeString(s)
			return base64.StdEncoding.EncodeToString(raw), err
		}); err != nil {
			return nil, err
		}
		std, err := json.Marshal(doc)
		if err != nil {
			return nil, err
		}
		return req, protojson.Unmarshal(std, req)
	}
	return nil, fmt.Errorf("content type %q", b.Headers["Content-Type"])
}

// otlpJSON is protojson with integer enums, then the ids rewritten from base64 to hex, written with sorted keys so
// the same request always makes the same bytes.
func otlpJSON(req *tracepb.TracesData) ([]byte, error) {
	raw, err := protojson.MarshalOptions{UseEnumNumbers: true}.Marshal(req)
	if err != nil {
		return nil, err
	}
	var doc any
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	if err := dec.Decode(&doc); err != nil {
		return nil, err
	}
	if err := convertIDs(doc, func(s string) (string, error) {
		b, err := base64.StdEncoding.DecodeString(s)
		return hex.EncodeToString(b), err
	}); err != nil {
		return nil, err
	}
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(doc); err != nil {
		return nil, err
	}
	return bytes.TrimRight(buf.Bytes(), "\n"), nil
}

func convertIDs(v any, conv func(string) (string, error)) error {
	switch x := v.(type) {
	case map[string]any:
		for k, val := range x {
			if s, ok := val.(string); ok && idKeys[k] {
				out, err := conv(s)
				if err != nil {
					return fmt.Errorf("%s: %w", k, err)
				}
				x[k] = out
				continue
			}
			if err := convertIDs(val, conv); err != nil {
				return err
			}
		}
	case []any:
		for _, item := range x {
			if err := convertIDs(item, conv); err != nil {
				return err
			}
		}
	}
	return nil
}
