import { runAcpServer } from './src/start';

await runAcpServer({
  agentInfo: { name: 'Kimi Code CLI', version: '2.7.3' },
  homeDir: process.env.KIMI_CODE_HOME,
});
