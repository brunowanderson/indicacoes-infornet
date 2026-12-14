// rótulos das tabelas no celular
function rotular(){for(const c of document.querySelectorAll('.stack td:not([data-l])')){let i=0,p=c;while(p=p.previousElementSibling)i+=p.colSpan;c.dataset.l=c.closest('table').rows[0].cells[i]?.textContent||''}}
rotular();

// máscara de CPF/CNPJ
function mascara(v){const d=v.replace(/\D/g,'').slice(0,14);
  if(d.length<=11)return d.replace(/(\d{3})(\d)/,'$1.$2').replace(/(\d{3})(\d)/,'$1.$2').replace(/(\d{3})(\d{1,2})$/,'$1-$2');
  return d.replace(/^(\d{2})(\d)/,'$1.$2').replace(/^(\d{2})\.(\d{3})(\d)/,'$1.$2.$3').replace(/\.(\d{3})(\d)/,'.$1/$2').replace(/(\d{4})(\d)/,'$1-$2');}

// consulta de CPF no SGP (usada no cadastro do admin e no portal do técnico)
function ligarVerificacao(urlBase,extra){
  const cpf=document.getElementById('cpf'),res=document.getElementById('sgpRes'),btn=document.getElementById('chk'),nome=document.getElementById('cliente');
  if(!cpf)return;
  let ultimo='';
  cpf.addEventListener('input',()=>{cpf.value=mascara(cpf.value);res.className='sgp';});
  async function verificar(){
    const d=cpf.value.replace(/\D/g,'');if(d.length!==11&&d.length!==14){res.className='sgp no';res.textContent='Digite um CPF (11 números) ou CNPJ (14 números).';return}
    const ex=extra?extra():'';if(d+ex===ultimo&&res.className!=='sgp')return;ultimo=d+ex;
    res.className='sgp wait';res.textContent='Consultando o SGP…';
    try{const r=await fetch(urlBase+'?cpf='+encodeURIComponent(d)+ex,{headers:{'Accept':'application/json'}});const j=await r.json();
      res.className='sgp '+(j.ok?(j.tipo==='ex'||j.tipo==='tardio'?'ret':'ok'):'no');res.textContent=j.msg;
      if(j.nome&&nome&&!nome.value)nome.value=j.nome;
      const forcar=document.getElementById('forcarBox');if(forcar)forcar.hidden=j.tipo!=='erro';
    }catch(e){res.className='sgp no';res.textContent='Não foi possível consultar agora. Tente de novo.'}
  }
  btn&&btn.addEventListener('click',verificar);cpf.addEventListener('blur',verificar);
}

// copiar texto (PIX, links)
document.addEventListener('click',e=>{const b=e.target.closest('[data-copiar]');if(!b)return;
  navigator.clipboard?.writeText(b.dataset.copiar).then(()=>{const t=b.textContent;b.textContent='Copiado!';setTimeout(()=>b.textContent=t,1500)},()=>prompt('Copie:',b.dataset.copiar));});

// confirmação antes de ações importantes
document.addEventListener('submit',e=>{const m=e.target.dataset.confirmar;if(m&&!confirm(m))e.preventDefault();});
