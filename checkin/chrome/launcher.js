// Only a trusted user click can open the extension. No page can read or edit the plan.
const launcher=document.getElementById('src-attendance')
if (launcher && window.top===window && location.origin===colaOrigin) {
  launcher.dataset.connected='true'
  launcher.addEventListener('click',event=>{
    if (event.isTrusted) chrome.runtime.sendMessage('open-settings')
  })
}
