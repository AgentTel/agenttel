/**
 * Whether a span failed. The server's is_error covers an OTel ERROR status and
 * an HTTP 5xx response with the status left unset; status_code 2 (ERROR) is the
 * fallback when a span comes without it.
 */
export function spanIsError(span: { is_error?: boolean | null; status_code?: number | null }): boolean {
  return span.is_error ?? span.status_code === 2
}
