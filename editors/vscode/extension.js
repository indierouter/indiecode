'use strict';

const vscode = require('vscode');
const { Connection } = require('./rpc');

function activate(context) {
  const sessions = new Map();
  const output = vscode.window.createOutputChannel('Indiecode');
  context.subscriptions.push(output, { dispose: () => {
    for (const client of sessions.values()) client.terminate();
    sessions.clear();
  } });

  async function workspace(editor) {
    if (!vscode.workspace.isTrusted) throw new Error('Open a trusted workspace to use Indiecode');
    const folder = editor && vscode.workspace.getWorkspaceFolder(editor.document.uri);
    if (folder) return folder;
    const folders = vscode.workspace.workspaceFolders || [];
    if (!folders.length) throw new Error('Open a workspace folder first');
    if (folders.length === 1) return folders[0];
    return vscode.window.showWorkspaceFolderPick({ placeHolder: 'Select the Indiecode workspace' });
  }

  function connection(folder, resume) {
    const cwd = folder.uri.fsPath;
    let client = sessions.get(cwd);
    if (client && !client.failure && !client.disposed) return client;
    const config = vscode.workspace.getConfiguration('indiecode');
    client = new Connection(config.get('executable', 'ic'), cwd, { plan: config.get('plan', true), resume });
    sessions.set(cwd, client);
    client.on('closed', () => {
      if (sessions.get(cwd) === client) sessions.delete(cwd);
    });
    client.on('log', text => output.append(text));
    client.on('event', event => {
      if (!event) return;
      if (event.type === 'content_delta' && typeof event.text === 'string') {
        if (event.text) {
          client.streamed = true;
          output.append(event.text);
        }
      } else if (event.type === 'tool_call') {
        client.streamed = false;
        output.appendLine(`\n[tool ${event.name}]`);
      } else if (event.type === 'verification') {
        output.appendLine(`\n[verification ${event.ok === true ? 'passed' : 'failed'}]`);
      }
    });
    return client;
  }

  function register(name, action) {
    context.subscriptions.push(vscode.commands.registerCommand(`indiecode.${name}`, async () => {
      try {
        await action();
      } catch (error) {
        const message = `Indiecode: ${error.message}`;
        output.appendLine(`\n[${message}]`);
        vscode.window.showErrorMessage(message);
      }
    }));
  }

  async function prompt(withSelection) {
    const editor = vscode.window.activeTextEditor;
    const folder = await workspace(editor);
    if (!folder) return;
    let selection = '';
    if (withSelection) {
      if (!editor || editor.selection.isEmpty || vscode.workspace.getWorkspaceFolder(editor.document.uri)?.uri.toString() !== folder.uri.toString()) {
        throw new Error('Select text in a file inside the workspace');
      }
      const document = vscode.workspace.asRelativePath(editor.document.uri, false);
      selection = `\n\nSelection from ${document}\n\n${editor.document.getText(editor.selection)}`;
    }
    const text = await vscode.window.showInputBox({ title: 'Indiecode prompt', ignoreFocusOut: true });
    if (!text?.trim()) return;
    const client = connection(folder);
    await client.ready;
    if (client.active !== null) throw new Error('An Indiecode prompt is already running in this workspace');
    client.streamed = false;
    output.show(true);
    output.appendLine(`\n[${folder.name} · ${client.session}]`);
    const reply = await client.request('prompt', { text: text + selection });
    if (reply.type === 'aborted') {
      output.appendLine('\n[aborted]');
    } else {
      if (!client.streamed && typeof reply.result === 'string' && reply.result) {
        output.append(reply.result);
      }
      output.appendLine('\n[done]');
    }
  }

  register('prompt', () => prompt(false));
  register('selection', () => prompt(true));
  register('steer', async () => {
    const folder = await workspace(vscode.window.activeTextEditor);
    if (!folder) return;
    const client = sessions.get(folder.uri.fsPath);
    if (!client || client.active === null) throw new Error('No Indiecode prompt is running');
    const text = await vscode.window.showInputBox({ title: 'Steer the current Indiecode turn' });
    if (text?.trim()) await client.control('steer', text);
  });
  register('abort', async () => {
    const folder = await workspace(vscode.window.activeTextEditor);
    if (!folder) return;
    const client = sessions.get(folder.uri.fsPath);
    if (!client) throw new Error('No Indiecode prompt is running');
    await client.control('abort');
  });
  register('status', async () => {
    const folder = await workspace(vscode.window.activeTextEditor);
    if (!folder) return;
    const client = sessions.get(folder.uri.fsPath);
    const status = client && await client.request('status');
    const message = status ? `Indiecode ${status.session_id} · ${status.active === null ? 'idle' : 'working'}` : 'No Indiecode session';
    output.appendLine(`\n[${message}]`);
    output.show(true);
  });
  register('resume', async () => {
    const folder = await workspace(vscode.window.activeTextEditor);
    if (!folder) return;
    const existing = sessions.get(folder.uri.fsPath);
    if (existing && !existing.failure && !existing.disposed) {
      throw new Error('Close the current session before resuming a saved session');
    }
    const id = await vscode.window.showInputBox({ title: 'Indiecode session ID', prompt: 'See /sessions in the terminal' });
    if (!id?.trim()) return;
    const client = connection(folder, id.trim());
    await client.ready;
    output.appendLine(`\n[resumed ${client.session}]`);
    output.show(true);
  });
  register('reset', async () => {
    const folder = await workspace(vscode.window.activeTextEditor);
    if (!folder) return;
    const client = sessions.get(folder.uri.fsPath);
    if (client) {
      sessions.delete(folder.uri.fsPath);
      client.terminate();
    }
  });
  context.subscriptions.push(vscode.workspace.onDidChangeWorkspaceFolders(event => {
    for (const folder of event.removed) {
      sessions.get(folder.uri.fsPath)?.terminate();
      sessions.delete(folder.uri.fsPath);
    }
  }));
}

module.exports = { activate };
