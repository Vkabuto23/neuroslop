function loopbackOrigin(defaultPort: string, override: string | undefined): string {
  const parsed = new URL(override ?? `http://localhost:${defaultPort}`);
  if (
    parsed.protocol !== "http:" ||
    !["localhost", "127.0.0.1", "[::1]"].includes(parsed.hostname) ||
    parsed.username ||
    parsed.password ||
    parsed.pathname !== "/" ||
    parsed.search ||
    parsed.hash
  ) {
    throw new Error("QA uses plain HTTP loopback origins with no credentials or paths");
  }
  return parsed.origin;
}

export const origins = {
  store: loopbackOrigin(process.env.NEUROSLOP_PORT ?? "8000", process.env.QA_APP_URL),
  xkassa: loopbackOrigin(process.env.XKASSA_PORT ?? "8001", process.env.QA_XKASSA_URL),
};
