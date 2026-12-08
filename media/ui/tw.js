// 화이트 테마는 Tailwind 기본 색을 그대로 쓴다. 글꼴만 사이트 서체로 지정한다.
tailwind.config = { theme: { extend: {
  fontFamily: { sans: ['IBM Plex Sans KR', 'Pretendard', 'system-ui', 'sans-serif'], mono: ['JetBrains Mono', 'ui-monospace', 'monospace'] },
} } };
