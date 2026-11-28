// Reproduce the extensionless resource that broke the production build in CI.
module.exports = new Proxy({}, {
  get: () => "/* latin */\n@font-face {\n  src: url(https://fonts.invalid/resource) format('woff2');\n}",
});
