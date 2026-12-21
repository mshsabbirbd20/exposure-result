# Build
docker build -t exposure-stage1 .

# Run
docker run -e PORT=8080 -p 8080:8080 exposure-stage1
