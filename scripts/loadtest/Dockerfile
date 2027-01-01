# The load generator: one static binary, nothing else in the image.
FROM golang:1.27 AS build
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY cmd ./cmd
COPY fleet ./fleet
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /fleet ./cmd/fleet

FROM scratch
COPY --from=build /fleet /fleet
USER 65534:65534
ENTRYPOINT ["/fleet"]
