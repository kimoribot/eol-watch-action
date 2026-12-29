module github.com/example/eol-watch-sample

go 1.21

require (
	github.com/gin-gonic/gin v1.9.1
	golang.org/x/text v0.14.0
	github.com/stretchr/testify v1.8.4
)

require (
	github.com/bytedance/sonic v1.9.1 // indirect
	github.com/davecgh/go-spew v1.1.1 // indirect
	gopkg.in/yaml.v3 v3.0.1 // indirect
)

require github.com/google/uuid v1.5.0

exclude gopkg.in/yaml.v2 v2.2.8

replace golang.org/x/net => golang.org/x/net v0.19.0
