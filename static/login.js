'use strict';
const form = document.getElementById('login');
form.addEventListener('submit', async event => {
  event.preventDefault();
  const submit = form.querySelector('button');
  const message = document.getElementById('login-notice');
  submit.disabled = true;
  message.hidden = true;
  try {
    const response = await fetch('/api/login', {method:'POST', headers:{'Content-Type':'application/json'},
      body:JSON.stringify(Object.fromEntries(new FormData(form)))});
    if (!response.ok) throw new Error((await response.json()).error);
    location.replace('/');
  } catch (error) {
    message.textContent = error.message;
    message.hidden = false;
  } finally {
    form.elements.password.value = '';
    submit.disabled = false;
  }
});
