// cdn.tailwindcss.com(3.4.17) 대신 미리 만든 CSS. 설정은 media/ui/tw.js와 같다.
module.exports = {
  content: ['/root/ib-rework/installbase/templates/**/*.html', '/root/ib-rework/media/ui/**/*.js', '/root/ib-rework/installbase/static/**/*.js', '/root/ib-rework/installbase/**/*.py'],
  theme: { extend: { fontFamily: { sans: ['IBM Plex Sans KR', 'Pretendard', 'system-ui', 'sans-serif'], mono: ['JetBrains Mono', 'ui-monospace', 'monospace'] } } },
};
