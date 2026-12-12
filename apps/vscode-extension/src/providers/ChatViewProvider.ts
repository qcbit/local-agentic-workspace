import * as vscode from 'vscode';
import * as path from 'path';
import * as fs from 'fs';
import { UdsClient } from '../ipc/UdsClient';

export class ChatViewProvider implements vscode.WebviewViewProvider {
    public static readonly viewType = 'localAgenticWorkspace.chatView';
    private _view?: vscode.WebviewView;

    constructor(
        private readonly _extensionUri: vscode.Uri,
        private readonly _udsClient: UdsClient
    ) { }

    public resolveWebviewView(
        webviewView: vscode.WebviewView,
        context: vscode.WebviewViewResolveContext,
        _token: vscode.CancellationToken,
    ) {
        this._view = webviewView;

        webviewView.webview.options = {
            enableScripts: true,
            localResourceRoots: [
                vscode.Uri.joinPath(this._extensionUri, 'out')
            ]
        };

        const scriptUri = webviewView.webview.asWebviewUri(
            vscode.Uri.joinPath(this._extensionUri, 'out', 'chat.js')
        );

        webviewView.webview.html = `
            <!DOCTYPE html>
            <html lang="en">
            <head>
                <meta charset="UTF-8">
                <meta name="viewport" content="width=device-width, initial-scale=1.0">
                <title>Agent Chat</title>
            </head>
            <body>
                <div id="root"></div>
                <script src="${scriptUri}"></script>
            </body>
            </html>
        `;

        // Listen for the agent's inner monologue from IPC
        this._udsClient.on('agentThinking', (message: string) => {
            if (this._view) {
                this._view.webview.postMessage({ 
                    command: 'agentThinking', 
                    text: message 
                });
            }
        });

        // Listen for the agent to forward the new reflecting state to the webview
        this._udsClient.on('agentReflecting', (message: string) => {
            if (this._view) {
                this._view.webview.postMessage({
                    command: 'agentReflecting',
                    text: message
                });
            }
        });

        // Listen for user actions from the React webview
        webviewView.webview.onDidReceiveMessage(async (data) => {
            switch (data.command || data.type) {
                case 'executeTask':
                    await this._executeTask(data.goal, data.autoApprove ?? false, data.messages || [], data.sessionId);
                    break;
                case 'stop_agent':
                    console.log("🛑 Received stop signal from UI. Routing to IPC...");
                    if (this._udsClient) {
                        this._udsClient.cancelTask();
                        webviewView.webview.postMessage({ type: 'agent_stopped' });
                    }
                    break;
                case 'reset_session':
                    this._udsClient.request('reset_session', {});
                    break;
                case 'restore_session':
                    this._udsClient.request('restore_session', { session_id: data.session_id });
                    break;
                case 'fetchHistory':
                    await this.handleFetchHistory(webviewView.webview, data.sessionId);
                    break;
                case 'loadHistoryList':
                    await this.handleLoadHistoryList(webviewView.webview, data.query);
                    break;
                case 'deleteHistory':
                    await this.handleDeleteHistory(webviewView.webview, data.sessionId);
                    break;
                case 'resume_task':
                    await this._resumeTask(data.mode, data.autoApprove ?? false);
                    break;
                case 'toggleAutoApprove':
                    if (this._udsClient) {
                        this._udsClient.setAutoApprove(data.enabled)
                            .then(response => {
                                console.log("Auto-approve updated:", response);
                                // Optionally notify the UI that the state changed successfully
                                webviewView.webview.postMessage({ 
                                    command: 'autoApproveUpdated', 
                                    enabled: data.enabled 
                                });
                            })
                            .catch(err => console.error("Failed to toggle auto-approve:", err));
                    }
                    break;
                case 'injectMessage':
                    if (this._udsClient) {
                        this._udsClient.injectMessage(data.text)
                            .then(response => {
                                console.log("Message injected on backend:", response);
                            })
                            .catch(err => console.error("Failed to inject message:", err));
                    }
                    break;
                case 'setReasoningEffort':
                    if (this._udsClient) {
                        try {
                            await this._udsClient.request('set_reasoning_effort', {
                                reasoning_effort: data.reasoning_effort
                            });
                        } catch (err) {
                            console.error("Failed to set reasoning effort:", err);
                        }
                    }
                    break;
            }
        });
    }

    private async handleLoadHistoryList(webview: vscode.Webview, query: string) {
        try {
            const response = await this._udsClient.request('load_history_list', { query: query || '' });
            const sessions = (response.sessions || []).map((s: any) => {
                let timestampEpoch = s.timestamp;
                if (typeof s.timestamp === 'string') {
                    timestampEpoch = new Date(s.timestamp.replace('Z', '') + 'Z').getTime();
                }
                return {
                    id: s.id,
                    title: s.title || `Session ${s.id.substring(0, 8)}...`,
                    timestamp: timestampEpoch || Date.now()
                };
            });
            webview.postMessage({ command: 'sessionList', sessions });
        } catch (error: any) {
            console.error("Failed to load history list via IPC:", error);
            webview.postMessage({ command: 'sessionList', sessions: [] });
        }
    }

    private async handleDeleteHistory(webview: vscode.Webview, sessionId: string) {
        try {
            await this._udsClient.request('delete_history', { session_id: sessionId });
            await this.handleLoadHistoryList(webview, '');
        } catch (error: any) {
            console.error("Failed to delete history session via IPC:", error);
        }
    }

    private async handleFetchHistory(webview: vscode.Webview, sessionId: string) {
        try {
            const response = await this._udsClient.request('fetch_history', { session_id: sessionId });
            const rawRows = response.history || [];
            const uiMessages: { role: string; content: string }[] = [];

            for (let i = 0; i < rawRows.length; i++) {
                const row = rawRows[i];
                let parsedContent = row.content;
                if (typeof row.content === 'string') {
                    try {
                        parsedContent = JSON.parse(row.content);
                    } catch {
                        parsedContent = row.content;
                    }
                }

                if (row.role === 'user') {
                    const text = typeof parsedContent === 'object' && parsedContent !== null
                        ? (parsedContent.text || JSON.stringify(parsedContent))
                        : String(parsedContent);
                    uiMessages.push({ role: 'user', content: text });
                } else if (row.role === 'assistant') {
                    // Extract the inner monologue reasoning from the assistant JSON turn
                    let obj = parsedContent;
                    if (typeof obj === 'string') {
                        try { obj = JSON.parse(obj); } catch { obj = null; }
                    }
                    if (obj && typeof obj === 'object' && obj.reasoning) {
                        uiMessages.push({ role: 'thought', content: String(obj.reasoning) });
                    }
                } else if (row.role === 'tool') {
                    // Check if the preceding assistant turn invoked 'finish_task'
                    let isFinishTask = false;
                    if (i > 0 && rawRows[i - 1].role === 'assistant') {
                        try {
                            const prevContent = typeof rawRows[i - 1].content === 'string'
                                ? JSON.parse(rawRows[i - 1].content)
                                : rawRows[i - 1].content;
                            const prevObj = typeof prevContent === 'string' ? JSON.parse(prevContent) : prevContent;
                            if (prevObj && prevObj.tool === 'finish_task') {
                                isFinishTask = true;
                            }
                        } catch {}
                    }
                    // Render final answers or terminal errors in the chat stream
                    const text = typeof parsedContent === 'string' ? parsedContent : JSON.stringify(parsedContent);
                    if (isFinishTask || i === rawRows.length - 1) {
                        uiMessages.push({ role: 'agent', content: text });
                    }
                }
            }

            webview.postMessage({ command: 'historyData', history: uiMessages });
        } catch (error: any) {
            webview.postMessage({ command: 'historyData', history: [], error: error.message });
        }
    }

    /**
     * Executes an agent task via the IPC socket and returns the result to the UI.
     */
    private async _executeTask(goal: string, autoApprove: boolean = false, chatHistory: any[] = [], sessionId?: string) {
        if (!this._view) return;

        let cleanGoal = goal;
        // 1. Initialize as an empty object instead of null
        let workflowConfig: any = {}; 

        // 2. Intercept the tag and load the JSON (Existing logic)
        const workflowMatch = /^@workflow:([\w-]+)\s*(.*)/is.exec(goal);
        if (workflowMatch) {
            const workflowId = workflowMatch[1];
            cleanGoal = workflowMatch[2].trim();
            
            const workspaceRoot = vscode.workspace.workspaceFolders?.[0]?.uri.fsPath || '';
            const workflowPath = path.join(workspaceRoot, 'warp', 'workflows', `${workflowId}.json`);
            
            if (fs.existsSync(workflowPath)) {
                workflowConfig = JSON.parse(fs.readFileSync(workflowPath, 'utf8'));
            } else {
                this._view.webview.postMessage({ command: 'agentError', text: `Workflow missing: ${workflowPath}` });
                return;
            }
        }

        // 🎯 3. ALWAYS inject the active workspace root, regardless of workflow status
        const activeWorkspace = vscode.workspace.workspaceFolders?.[0]?.uri.fsPath || '';
        workflowConfig.workspace_root = activeWorkspace;

        try {
            // 4. Bundle the JSON into the UDS payload
            const payload = {
                session_id: sessionId,
                goal: cleanGoal,
                auto_approve: autoApprove,
                workflow_config: workflowConfig, // This now reliably contains the workspace_root
                history: chatHistory
            };
            
            const result = await this._udsClient.request('execute_agent_task', payload);

            if (result && result.status === 'paused_max_iterations') {
                this._view.webview.postMessage({ command: 'agentPaused' });
            } else {
                let responseText = result?.final_observation || JSON.stringify(result, null, 2);
                this._view.webview.postMessage({ command: 'agentResponse', text: responseText });
            }
        } catch (error: any) {
            this._view.webview.postMessage({ 
                command: 'agentError', 
                text: error.message || 'Error communicating with orchestrator.' 
            });
        }
    }

    /**
     * Resumes an agent task via the IPC socket and returns the result to the UI.
     */
    private async _resumeTask(mode: string, autoApprove: boolean = false) {
        if (!this._view) return;

        try {
            const payload = {
                mode: mode,
                auto_approve: autoApprove
            };
            const result = await this._udsClient.request('resume_agent_task', payload);

            if (result && result.status === 'paused_max_iterations') {
                this._view.webview.postMessage({ command: 'agentPaused' });
            } else {
                let responseText = result?.final_observation || JSON.stringify(result, null, 2);
                this._view.webview.postMessage({ command: 'agentResponse', text: responseText });
            }
        } catch (error: any) {
            this._view.webview.postMessage({ 
                command: 'agentError', 
                text: error.message || 'Error communicating with orchestrator.' 
            });
        }
    }

    /**
     * Proactively injects a prompt into the chat stream from external events (e.g. terminal errors).
     */
    public injectProactiveMessage(displayText: string, executionText: string) {
        if (this._view) {
            // Display the clean prompt in the React message list
            this._view.webview.postMessage({ command: 'injectMessage', text: displayText });
            
            // Dispatch the hidden, rule-heavy task directly to the orchestrator
            this._executeTask(executionText, false);
        } else {
            vscode.commands.executeCommand('localAgenticWorkspace.chatView.focus').then(() => {
                setTimeout(() => this.injectProactiveMessage(displayText, executionText), 500);
            });
        }
    }
}
