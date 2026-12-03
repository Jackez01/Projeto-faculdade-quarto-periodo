import csv
from functools import wraps

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import redirect_to_login
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, ProtectedError
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from .forms import (
    CategoriaForm, FiltroMovimentacaoForm, MovimentacaoForm, NovaSenhaForm,
    ProdutoForm, UsuarioCreateForm, UsuarioEditForm,
)
from .models import Categoria, Movimentacao, Produto
from .perfis import eh_proprietario, perfil_do_usuario

User = get_user_model()

AJUDA_SENHA = 'A senha precisa ter pelo menos 8 caracteres e não pode ser só números nem uma senha muito comum.'


def proprietario_required(view):
    """Só deixa passar o proprietário. Os demais voltam para a lista de produtos com um aviso."""
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path())
        if not eh_proprietario(request.user):
            messages.error(request, 'Apenas o proprietário pode acessar essa página.')
            return redirect('produto_list')
        return view(request, *args, **kwargs)
    return wrapper


# ---------- Auxiliares de CSV ----------

def _texto_csv(valor):
    """Evita 'injeção de fórmula': se o texto começa com =, +, - ou @, o Excel
    poderia executá-lo como fórmula. Um apóstrofo na frente impede isso."""
    texto = '' if valor is None else str(valor)
    if texto and texto[0] in ('=', '+', '-', '@'):
        return "'" + texto
    return texto


def _numero_csv(valor):
    """Número com vírgula decimal, o formato que o Excel em português espera."""
    return f'{valor:.2f}'.replace('.', ',')


def _nova_resposta_csv(nome_base):
    agora = timezone.localtime().strftime('%Y%m%d_%H%M')
    resposta = HttpResponse(content_type='text/csv; charset=utf-8')
    resposta['Content-Disposition'] = f'attachment; filename="{nome_base}_{agora}.csv"'
    resposta.write('\ufeff')  # marca de codificação: faz o Excel mostrar os acentos corretamente
    return resposta, csv.writer(resposta, delimiter=';')


# ---------- Categorias ----------

@login_required
def categoria_list(request):
    categorias = Categoria.objects.annotate(total_produtos=Count('produtos')).order_by('nome')
    return render(request, 'estoque/categoria_list.html', {
        'categorias': categorias,
        'pode_editar': eh_proprietario(request.user),
    })


@proprietario_required
def categoria_create(request):
    form = CategoriaForm(request.POST or None)
    if form.is_valid():
        form.save()
        messages.success(request, 'Categoria cadastrada.')
        return redirect('categoria_list')
    return render(request, 'estoque/categoria_form.html', {'form': form, 'titulo': 'Nova categoria'})


@proprietario_required
def categoria_update(request, pk):
    categoria = get_object_or_404(Categoria, pk=pk)
    form = CategoriaForm(request.POST or None, instance=categoria)
    if form.is_valid():
        form.save()
        messages.success(request, 'Categoria atualizada.')
        return redirect('categoria_list')
    return render(request, 'estoque/categoria_form.html', {'form': form, 'titulo': 'Editar categoria'})


@proprietario_required
def categoria_delete(request, pk):
    categoria = get_object_or_404(Categoria, pk=pk)
    if request.method == 'POST':
        try:
            categoria.delete()
            messages.success(request, 'Categoria excluída.')
        except ProtectedError:
            messages.error(request, 'Esta categoria tem produtos vinculados e não pode ser excluída.')
        return redirect('categoria_list')
    return render(request, 'estoque/categoria_confirm_delete.html', {'categoria': categoria})


# ---------- Produtos ----------

@login_required
def produto_list(request):
    produtos = Produto.objects.select_related('categoria').order_by('nome')
    return render(request, 'estoque/produto_list.html', {
        'produtos': produtos,
        'pode_editar': eh_proprietario(request.user),
    })


@login_required
def produto_exportar(request):
    produtos = Produto.objects.select_related('categoria').order_by('nome')
    resposta, escritor = _nova_resposta_csv('produtos')
    escritor.writerow([
        'ID', 'Produto', 'Descrição', 'Categoria',
        'Quantidade em estoque', 'Valor', 'Estoque mínimo', 'Situação',
    ])
    for p in produtos:
        escritor.writerow([
            p.pk,
            _texto_csv(p.nome),
            _texto_csv(p.descricao),
            _texto_csv(p.categoria.nome),
            p.quantidade,
            _numero_csv(p.valor),
            p.estoque_minimo,
            'Abaixo do mínimo' if p.abaixo_do_minimo else 'OK',
        ])
    return resposta


@proprietario_required
def produto_create(request):
    form = ProdutoForm(request.POST or None)
    if form.is_valid():
        form.save()
        messages.success(request, 'Produto cadastrado.')
        return redirect('produto_list')
    return render(request, 'estoque/produto_form.html', {'form': form, 'titulo': 'Novo produto'})


@proprietario_required
def produto_update(request, pk):
    produto = get_object_or_404(Produto, pk=pk)
    form = ProdutoForm(request.POST or None, instance=produto)
    if form.is_valid():
        form.save()
        messages.success(request, 'Produto atualizado.')
        return redirect('produto_list')
    return render(request, 'estoque/produto_form.html', {'form': form, 'titulo': 'Editar produto'})


@proprietario_required
def produto_delete(request, pk):
    produto = get_object_or_404(Produto, pk=pk)
    if request.method == 'POST':
        try:
            produto.delete()
            messages.success(request, 'Produto excluído.')
        except ProtectedError:
            messages.error(request, 'Este produto tem movimentações registradas e não pode ser excluído.')
        return redirect('produto_list')
    return render(request, 'estoque/produto_confirm_delete.html', {'produto': produto})


# ---------- Movimentações ----------

def _movimentacoes_filtradas(request):
    """Aplica os filtros da URL. Usado na lista e na exportação, para as duas mostrarem o mesmo recorte."""
    movs = Movimentacao.objects.select_related('produto', 'usuario').order_by('-data', '-id')

    filtro = FiltroMovimentacaoForm(request.GET or None)
    if filtro.is_valid():
        dados = filtro.cleaned_data
        if dados['produto']:
            movs = movs.filter(produto=dados['produto'])
        if dados['tipo']:
            movs = movs.filter(tipo=dados['tipo'])
        if dados['usuario']:
            movs = movs.filter(usuario=dados['usuario'])
        if dados['data_inicio']:
            movs = movs.filter(data__date__gte=dados['data_inicio'])
        if dados['data_fim']:
            movs = movs.filter(data__date__lte=dados['data_fim'])
    return movs, filtro


@login_required
def movimentacao_list(request):
    movs, filtro = _movimentacoes_filtradas(request)

    paginator = Paginator(movs, 25)
    page = paginator.get_page(request.GET.get('page'))

    params = request.GET.copy()
    params.pop('page', None)

    return render(request, 'estoque/movimentacao_list.html', {
        'page': page,
        'filtro': filtro,
        'total': paginator.count,
        'querystring': params.urlencode(),
    })


@login_required
def movimentacao_exportar(request):
    movs, _ = _movimentacoes_filtradas(request)
    movs = movs.select_related('produto__categoria').prefetch_related('usuario__groups')

    resposta, escritor = _nova_resposta_csv('movimentacoes')
    escritor.writerow([
        'ID', 'Data', 'Produto', 'Categoria', 'Tipo', 'Quantidade',
        'Valor unitário', 'Valor total', 'Usuário', 'Nome do usuário', 'Perfil',
    ])
    for m in movs:
        escritor.writerow([
            m.pk,
            timezone.localtime(m.data).strftime('%d/%m/%Y %H:%M'),
            _texto_csv(m.produto.nome),
            _texto_csv(m.produto.categoria.nome),
            m.get_tipo_display(),
            m.quantidade,
            _numero_csv(m.valor_unitario),
            _numero_csv(m.valor_total),
            _texto_csv(m.usuario.username),
            _texto_csv(m.usuario.first_name),
            perfil_do_usuario(m.usuario),
        ])
    return resposta


@login_required
def movimentacao_create(request):
    form = MovimentacaoForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        with transaction.atomic():
            produto = Produto.objects.select_for_update().get(pk=form.cleaned_data['produto'].pk)
            mov = form.save(commit=False)

            if mov.tipo == Movimentacao.SAIDA and mov.quantidade > produto.quantidade:
                form.add_error(None, f'Estoque insuficiente: há apenas {produto.quantidade} unidade(s).')
            else:
                mov.usuario = request.user
                if mov.tipo == Movimentacao.ENTRADA:
                    produto.quantidade += mov.quantidade
                else:
                    produto.quantidade -= mov.quantidade
                produto.save(update_fields=['quantidade'])
                mov.save()

                messages.success(request, 'Movimentação registrada.')
                if produto.abaixo_do_minimo:
                    messages.warning(
                        request,
                        f'Atenção: "{produto.nome}" está abaixo do estoque mínimo '
                        f'({produto.quantidade} de {produto.estoque_minimo}).'
                    )
                return redirect('movimentacao_list')
    return render(request, 'estoque/movimentacao_form.html', {'form': form})


# ---------- Usuários ----------

@proprietario_required
def usuario_list(request):
    usuarios = list(
        User.objects.annotate(total_mov=Count('movimentacoes'))
        .prefetch_related('groups')
        .order_by('first_name', 'username')
    )
    for u in usuarios:
        u.perfil = perfil_do_usuario(u)
    return render(request, 'estoque/usuario_list.html', {'usuarios': usuarios})


@proprietario_required
def usuario_create(request):
    form = UsuarioCreateForm(request.POST or None)
    if form.is_valid():
        form.save()
        messages.success(request, 'Usuário criado.')
        return redirect('usuario_list')
    return render(request, 'estoque/usuario_form.html', {
        'form': form, 'titulo': 'Novo usuário', 'ajuda': AJUDA_SENHA,
    })


@proprietario_required
def usuario_update(request, pk):
    usuario = get_object_or_404(User, pk=pk)
    si_mesmo = usuario.pk == request.user.pk
    form = UsuarioEditForm(request.POST or None, usuario=usuario, editando_a_si_mesmo=si_mesmo)
    if form.is_valid():
        form.save()
        messages.success(request, 'Usuário atualizado.')
        return redirect('usuario_list')
    return render(request, 'estoque/usuario_form.html', {
        'form': form, 'titulo': f'Editar usuário: {usuario.username}',
    })


@proprietario_required
def usuario_password(request, pk):
    usuario = get_object_or_404(User, pk=pk)
    form = NovaSenhaForm(request.POST or None, usuario=usuario)
    if form.is_valid():
        form.save()
        messages.success(request, f'Senha de "{usuario.username}" alterada.')
        return redirect('usuario_list')
    return render(request, 'estoque/usuario_form.html', {
        'form': form, 'titulo': f'Nova senha: {usuario.username}', 'ajuda': AJUDA_SENHA,
    })


@proprietario_required
def usuario_delete(request, pk):
    usuario = get_object_or_404(User, pk=pk)

    if usuario.pk == request.user.pk:
        messages.error(request, 'Você não pode excluir o seu próprio usuário.')
        return redirect('usuario_list')

    total_mov = usuario.movimentacoes.count()

    if request.method == 'POST':
        if total_mov:
            messages.error(
                request,
                f'"{usuario.username}" tem {total_mov} movimentação(ões) registrada(s) e não pode ser excluído. '
                'Desative o usuário em Editar.'
            )
            return redirect('usuario_list')
        nome = usuario.username
        try:
            usuario.delete()
            messages.success(request, f'Usuário "{nome}" excluído.')
        except ProtectedError:
            messages.error(request, f'"{nome}" tem registros vinculados e não pode ser excluído. Desative o usuário.')
        return redirect('usuario_list')

    return render(request, 'estoque/usuario_confirm_delete.html', {
        'usuario': usuario,
        'total_mov': total_mov,
    })