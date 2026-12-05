"""Renombra en Django los campos de Pago que llevaban «payu» en el nombre.

Sólo cambia el estado de las migraciones: las columnas de la base siguen siendo
`referencia_payu` / `estado_payu` (el modelo las apunta con `db_column`). Así esta
migración no ejecuta SQL y los procesos viejos que siguen corriendo durante el deploy no
se rompen.
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('commerce', '0002_alter_detallepedido_options_alter_envio_options_and_more'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[],
            state_operations=[
                migrations.RenameField(model_name='pago', old_name='referencia_payu', new_name='referencia'),
                migrations.AlterField(
                    model_name='pago',
                    name='referencia',
                    field=models.CharField(db_column='referencia_payu', db_index=True, max_length=64, unique=True),
                ),
                migrations.RenameField(model_name='pago', old_name='estado_payu', new_name='estado_pasarela'),
                migrations.AlterField(
                    model_name='pago',
                    name='estado_pasarela',
                    field=models.CharField(blank=True, db_column='estado_payu', default='', max_length=10),
                ),
            ],
        ),
    ]
